"""Spring이 최근 대화와 권한 범위를 전달하는 대화형 기억 검색."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.service_auth import require_spring
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.chat import no_searchable_spaces

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/ai", tags=["Chat"], dependencies=[Depends(require_spring)])


@router.post("/chat", response_model=ChatResponse, responses={
    503: {"description": "대화 검색 미설정 또는 의존 서비스 오류"},
    504: {"description": "대화 검색 제한 시간 초과"},
})
async def chat_search(body: ChatRequest, request: Request) -> ChatResponse:
    if not body.space_ids:
        return no_searchable_spaces()
    service = getattr(request.app.state, "chat_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="대화 검색 서비스가 준비되지 않았습니다.")
    try:
        return await service.chat(body)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="대화 검색 시간이 초과되었습니다.") from None
    except Exception as error:
        # 모델 예외에는 대화 원문이나 키가 포함될 수 있으므로 종류만 기록합니다.
        logger.error("대화 검색 처리 실패: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="대화 검색을 처리할 수 없습니다.") from None
