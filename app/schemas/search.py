"""문서 기준 의미 검색 요청과 응답."""

from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_QUERY_LENGTH = 500
MAX_SPACE_IDS = 100

BookmarkId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "query": "그 리액트 버전 비교하는 글 뭐였지", "space_ids": [3, 8, 12],
        "top_k": 10,
        "saved_from": "2026-11-01T00:00:00.000+09:00",
        "saved_to": "2026-11-24T00:00:00.000+09:00",
    }]})

    query: str = Field(min_length=1, max_length=MAX_QUERY_LENGTH)
    space_ids: list[BookmarkId] = Field(max_length=MAX_SPACE_IDS)
    top_k: int = Field(default=10, strict=True, ge=1, le=50)
    saved_from: AwareDatetime | None = None
    saved_to: AwareDatetime | None = None

    @field_validator("query")
    @classmethod
    def reject_blank_query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("검색어를 입력해주세요.")
        return value

    @field_validator("space_ids")
    @classmethod
    def unique_spaces(cls, values: list[int]) -> list[int]:
        return list(dict.fromkeys(values))

    @field_validator("saved_from", "saved_to", mode="before")
    @classmethod
    def require_offset_datetime(cls, value):
        if value is None or isinstance(value, datetime):
            return value
        if isinstance(value, str) and "T" in value:
            return datetime.fromisoformat(value)
        raise ValueError("날짜 조건에는 시간대를 포함한 ISO 8601 일시를 보내주세요.")

    @model_validator(mode="after")
    def validate_date_range(self):
        if self.saved_from and self.saved_to and self.saved_from > self.saved_to:
            raise ValueError("시작 시각은 종료 시각보다 늦을 수 없습니다.")
        return self


class SearchResult(BaseModel):
    bookmark_id: BookmarkId
    similarity: float = Field(ge=-1, le=1, allow_inf_nan=False)


class SearchResponse(BaseModel):
    query: str
    results: list[SearchResult]
