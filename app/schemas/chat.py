"""Spring 대화 검색 계약과 모델의 내부 검색 조건."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.search import MAX_QUERY_LENGTH, MAX_SPACE_IDS, BookmarkId, SearchRequest, SearchResult


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def reject_blank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("대화 내용은 공백일 수 없습니다.")
        return value


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "messages": [
            {"role": "user", "content": "그 글"},
            {"role": "assistant", "content": "어떤 주제인가요?"},
            {"role": "user", "content": "리액트"},
        ],
        "space_ids": [1, 3], "top_k": 5,
    }]})

    messages: list[ChatMessage] = Field(min_length=1, max_length=10)
    space_ids: list[BookmarkId] = Field(max_length=MAX_SPACE_IDS)
    top_k: int = Field(default=10, strict=True, ge=1, le=50)

    @field_validator("space_ids")
    @classmethod
    def unique_spaces(cls, values: list[int]) -> list[int]:
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def require_latest_question(self):
        if self.messages[-1].role != "user":
            raise ValueError("마지막 메시지는 이번 사용자 질문이어야 합니다.")
        return self


class ChatResponse(BaseModel):
    reply: str = Field(min_length=1, max_length=1000)
    needs_clarification: bool = Field(strict=True)
    results: list[SearchResult]


class ChatSearchPlan(BaseModel):
    """모델은 검색 조건만 만듭니다. 권한·북마크 ID·검색 결과는 생성하지 않습니다."""

    model_config = ConfigDict(extra="forbid", revalidate_instances="always")

    needs_clarification: bool = Field(strict=True, description="검색 조건이 부족하거나 모호하면 true")
    clarification_question: str | None = Field(default=None, min_length=1, max_length=1000,
                                              description="모호할 때 필요한 한 가지 확인 질문")
    query: str | None = Field(default=None, min_length=1, max_length=MAX_QUERY_LENGTH,
                              description="최근 대화를 종합한 독립적인 검색어. 날짜 조건은 별도 필드로 분리")
    saved_from: AwareDatetime | None = Field(default=None, description="최초 저장 시각 하한, 포함")
    saved_to: AwareDatetime | None = Field(default=None, description="최초 저장 시각 상한, 미포함")

    @field_validator("saved_from", "saved_to", mode="before")
    @classmethod
    def require_offset_datetime(cls, value):
        return SearchRequest.require_offset_datetime(value)

    @model_validator(mode="after")
    def validate_plan(self):
        if self.saved_from and self.saved_to and self.saved_from > self.saved_to:
            raise ValueError("시작 시각은 종료 시각보다 늦을 수 없습니다.")
        if self.needs_clarification:
            if not self.clarification_question or not self.clarification_question.strip():
                raise ValueError("모호한 요청에는 확인 질문이 필요합니다.")
        elif not self.query or not self.query.strip():
            raise ValueError("검색할 때는 검색어가 필요합니다.")
        return self
