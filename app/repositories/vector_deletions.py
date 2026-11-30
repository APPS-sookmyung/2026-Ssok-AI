"""북마크의 저장·삭제·이동을 직렬화하고 영구 삭제 기록을 확인합니다."""

from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class VectorTargetDeleted(Exception):
    """Spring이 삭제한 북마크나 스페이스에는 벡터를 다시 저장할 수 없습니다."""


async def check_vector_target(session: AsyncSession, bookmark_id: int, space_id: int,
                              *, moving: bool = False) -> int | None:
    # 북마크별 배타 잠금을 먼저 잡아 저장·삭제·이동이 서로 끼어들지 못하게 합니다.
    await session.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": bookmark_id})
    current_space = await session.scalar(text(
        "SELECT space_id FROM content_vectors WHERE bookmark_id = :bookmark_id"
    ), {"bookmark_id": bookmark_id})
    # 재분석은 이미 이동된 위치를 유지합니다. 이동은 출발지와 목적지를 모두 검사합니다.
    spaces = {current_space if current_space is not None else space_id}
    if moving:
        spaces.add(space_id)
    # 기존 스페이스 삭제 기록도 유지합니다. 행 잠금/쓰기는 이 잠금 다음에 수행합니다.
    for target in sorted(spaces):
        await session.execute(text("SELECT pg_advisory_xact_lock_shared(-CAST(:key AS bigint))"), {"key": target})
    deleted = await session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM vector_deletions
            WHERE (scope = 'bookmark' AND target_id = :bookmark_id)
               OR (scope = 'space' AND target_id = ANY(CAST(:space_ids AS bigint[])))
        )
    """), {"bookmark_id": bookmark_id, "space_ids": sorted(spaces)})
    if deleted:
        raise VectorTargetDeleted
    return current_space


_DELETE = {
    "bookmark": text("DELETE FROM content_vectors WHERE bookmark_id = :target_id"),
    "space": text("DELETE FROM content_vectors WHERE space_id = :target_id"),
}


async def delete_vectors(session: AsyncSession, scope: Literal["bookmark", "space"], target_id: int) -> None:
    lock_key = target_id if scope == "bookmark" else -target_id
    async with session.begin():
        await session.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": lock_key})
        await session.execute(text("""
            INSERT INTO vector_deletions (scope, target_id) VALUES (:scope, :target_id)
            ON CONFLICT (scope, target_id) DO NOTHING
        """), {"scope": scope, "target_id": target_id})
        await session.execute(_DELETE[scope], {"target_id": target_id})


async def move_vector(session: AsyncSession, bookmark_id: int, space_id: int) -> bool:
    """임베딩을 재생성하지 않고 위치만 갱신합니다. 없는/삭제된 벡터는 False입니다."""
    async with session.begin():
        try:
            current_space = await check_vector_target(session, bookmark_id, space_id, moving=True)
        except VectorTargetDeleted:
            return False
        if current_space is None:
            return False
        if current_space != space_id:
            await session.execute(text("""
                UPDATE content_vectors
                SET space_id = :space_id, updated_at = CURRENT_TIMESTAMP
                WHERE bookmark_id = :bookmark_id
            """), {"bookmark_id": bookmark_id, "space_id": space_id})
        return True
