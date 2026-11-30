"""Spring이 DB 변경 커밋 후 호출하는 북마크 벡터 삭제·이동 API."""

import asyncio
import logging
from contextlib import asynccontextmanager
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response, Security, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.session import get_session
from app.repositories.vector_deletions import delete_vectors, move_vector


delete_key = APIKeyHeader(name="X-AI-Secret", auto_error=False)
logger = logging.getLogger(__name__)
VECTOR_CHANGE_TIMEOUT_SECONDS = 10


def authorize_vector_change(token: Annotated[str | None, Security(delete_key)]) -> None:
    configured = settings.VECTOR_DELETE_SECRET
    if configured is None or not configured.get_secret_value().strip():
        raise HTTPException(status_code=503, detail="벡터 변경 인증이 설정되지 않았습니다.")
    if token is None or not compare_digest(token.encode(), configured.get_secret_value().encode()):
        raise HTTPException(status_code=401, detail="벡터 변경 인증에 실패했습니다.")


class VectorSpaceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_id: int = Field(strict=True, gt=0, le=2**63 - 1)


router = APIRouter(
    prefix="/api/v1/ai/bookmarks", tags=["Vectors"], dependencies=[Depends(authorize_vector_change)],
    responses={401: {"description": "인증 실패"}, 503: {"description": "인증 미설정 또는 DB 오류"},
               504: {"description": "변경 제한 시간 초과"}},
)


@asynccontextmanager
async def vector_change(bookmark_id: int):
    try:
        async with asyncio.timeout(VECTOR_CHANGE_TIMEOUT_SECONDS):
            yield
    except TimeoutError:
        raise HTTPException(status_code=504, detail="벡터 변경 시간이 초과되었습니다.") from None
    except SQLAlchemyError as error:
        logger.error("벡터 변경 DB 오류 (bookmark_id=%s): %s", bookmark_id, type(error).__name__)
        raise HTTPException(status_code=503, detail="벡터를 변경할 수 없습니다.") from None


@router.delete("/{bookmark_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_bookmark_vector(
    bookmark_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    async with vector_change(bookmark_id):
        await delete_vectors(session, "bookmark", bookmark_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{bookmark_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response,
              responses={404: {"description": "벡터가 아직 없거나 삭제됨"}})
async def update_bookmark_space(
    bookmark_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    body: VectorSpaceUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    async with vector_change(bookmark_id):
        found = await move_vector(session, bookmark_id, body.space_id)
    if not found:
        raise HTTPException(status_code=404, detail="변경할 벡터가 없습니다.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
