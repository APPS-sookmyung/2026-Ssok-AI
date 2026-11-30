"""메타데이터 마이그레이션 적용 후 사용할 벡터 저장소."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.vector_deletions import check_vector_target
from app.schemas.embedding import BookmarkContent, validate_embedding


class SupersededAnalysisError(Exception):
    """아직 접수되지 않았거나 더 최신 요청으로 대체된 분석 결과입니다."""


_REGISTER = text("""
    INSERT INTO bookmark_analysis_requests (bookmark_id, analysis_request_id)
    VALUES (:bookmark_id, :analysis_request_id)
    ON CONFLICT (bookmark_id) DO UPDATE SET
        analysis_request_id = EXCLUDED.analysis_request_id
""")

_CURRENT_REQUEST = text("""
    SELECT analysis_request_id FROM bookmark_analysis_requests
    WHERE bookmark_id = :bookmark_id FOR UPDATE
""")


_UPSERT = text("""
    INSERT INTO content_vectors
        (bookmark_id, space_id, embedding, title, summary, saved_at)
    VALUES
        (:bookmark_id, :space_id, CAST(:embedding AS vector), :title, :summary, :saved_at)
    ON CONFLICT (bookmark_id) DO UPDATE SET
        space_id = content_vectors.space_id,
        embedding = EXCLUDED.embedding,
        title = EXCLUDED.title,
        summary = EXCLUDED.summary,
        saved_at = COALESCE(content_vectors.saved_at, EXCLUDED.saved_at),
        updated_at = CURRENT_TIMESTAMP
""")


class ContentVectorRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], dimensions: int) -> None:
        if type(dimensions) is not int or dimensions <= 0:
            raise ValueError("벡터 차원은 양의 정수여야 합니다.")
        self.sessions = sessions
        self.dimensions = dimensions

    async def register_analysis(self, bookmark_id: int, request_id: UUID) -> None:
        if type(bookmark_id) is not int or not 0 < bookmark_id <= 2**63 - 1:
            raise ValueError("북마크 ID는 양의 BIGINT여야 합니다.")
        if not isinstance(request_id, UUID):
            raise ValueError("분석 요청 UUID가 필요합니다.")
        async with self.sessions.begin() as session:
            await session.execute(_REGISTER, {
                "bookmark_id": bookmark_id, "analysis_request_id": request_id,
            })

    async def upsert(self, content: BookmarkContent, embedding: Sequence[float]) -> None:
        vector = validate_embedding(embedding, self.dimensions)
        parameters = {
            "bookmark_id": content.bookmark_id,
            "space_id": content.space_id,
            "embedding": "[" + ",".join(str(value) for value in vector) + "]",
            "title": content.title,
            "summary": content.summary,
            "saved_at": content.saved_at,
        }
        async with self.sessions.begin() as session:
            # 위치 변경은 PATCH가 담당합니다. 늦게 끝난 재분석은 현재 위치를 유지합니다.
            await check_vector_target(session, content.bookmark_id, content.space_id)
            # 요청 등록과 같은 행을 잠가 확인 직후 새 요청이 끼어들지 못하게 합니다.
            # 모델 호출 동안에는 잠금을 잡지 않습니다. 별도 worker도 같은 DB를 사용합니다.
            current = await session.scalar(_CURRENT_REQUEST, {"bookmark_id": content.bookmark_id})
            if current != content.analysis_request_id:
                raise SupersededAnalysisError()
            await session.execute(_UPSERT, parameters)
