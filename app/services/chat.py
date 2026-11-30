"""최근 대화 해석 결과를 기존 권한 범위 검색에 연결합니다."""

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
import math
from typing import Protocol
from zoneinfo import ZoneInfo

from app.schemas.chat import ChatMessage, ChatRequest, ChatResponse, ChatSearchPlan
from app.schemas.search import SearchRequest
from app.services.retrieval import SearchService

KST = ZoneInfo("Asia/Seoul")


def current_time() -> datetime:
    return datetime.now(KST)


def no_searchable_spaces() -> ChatResponse:
    return ChatResponse(reply="검색할 수 있는 스페이스가 없어요.", needs_clarification=False, results=[])


class ChatInterpreter(Protocol):
    async def interpret_search(self, messages: Sequence[ChatMessage], *, now: datetime) -> ChatSearchPlan: ...


class ChatSearchService:
    def __init__(self, interpreter: ChatInterpreter, search_service: SearchService,
                 *, timeout_seconds: float = 30.0, clock: Callable[[], datetime] = current_time):
        if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("대화 검색 제한 시간은 유한한 양수여야 합니다.")
        self.interpreter = interpreter
        self.search_service = search_service
        self.timeout_seconds = timeout_seconds
        self.clock = clock

    async def chat(self, request: ChatRequest) -> ChatResponse:
        if not request.space_ids:
            return no_searchable_spaces()
        async with asyncio.timeout(self.timeout_seconds):
            now = self.clock()
            if now.utcoffset() is None:
                raise ValueError("대화 검색 기준 시각에는 시간대가 필요합니다.")
            plan = ChatSearchPlan.model_validate(await self.interpreter.interpret_search(
                tuple(request.messages), now=now.astimezone(KST)))
            if plan.needs_clarification:
                return ChatResponse(reply=plan.clarification_question.strip(),
                                    needs_clarification=True, results=[])
            # 스페이스와 결과 수는 모델 출력이 아니라 검증된 Spring 요청에서 가져옵니다.
            found = await self.search_service.search(SearchRequest(
                query=plan.query.strip(), space_ids=list(request.space_ids), top_k=request.top_k,
                saved_from=plan.saved_from, saved_to=plan.saved_to,
            ))
        if not found.results:
            reply = "조건에 맞는 자료를 찾지 못했어요. 기억나는 주제나 저장 시기를 조금 다르게 알려주세요."
        elif len(found.results) == 1:
            reply = "이 자료를 찾으셨나요?"
        else:
            reply = "이 자료들을 찾으셨나요? 기억나는 주제나 저장 시기를 더 알려주시면 후보를 좁혀드릴게요."
        return ChatResponse(reply=reply, needs_clarification=False, results=found.results)
