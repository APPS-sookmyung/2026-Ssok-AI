# app/schemas/llm_output.py
from datetime import datetime
from enum import Enum
import re
from typing import List, Optional
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, field_validator

# 1. API 요청 스키마
class SummaryRequest(BaseModel):
    bookmark_id: int = Field(strict=True, gt=0, le=2**63 - 1, description="북마크 식별자")
    url: HttpUrl = Field(description="요약할 웹사이트 URL")
    callback_url: HttpUrl = Field(description="분석 완료 결과를 전달받을 콜백(스프링) URL")
    space_id: int = Field(strict=True, gt=0, le=2**63 - 1, description="북마크가 속한 스페이스 ID")
    saved_at: AwareDatetime = Field(description="최초 저장 시각: YYYY-MM-DDTHH:mm:ss.sss±HH:mm")
    analysis_request_id: UUID = Field(description="Spring이 분석 요청마다 생성한 UUID")

    @field_validator("saved_at", mode="before")
    @classmethod
    def read_saved_at(cls, value):
        if isinstance(value, datetime):
            return value
        if isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-](?:[01]\d|2[0-3]):[0-5]\d", value
        ):
            return datetime.fromisoformat(value)
        raise ValueError("saved_at은 YYYY-MM-DDTHH:mm:ss.sss±HH:mm 형식이어야 합니다.")

# 2. LLM은 요약·분류를 생성하고, 콜백 결과에는 크롤러의 제목을 별도로 추가합니다.
class LLMAnalysisOutput(BaseModel):
    summary: str = Field(description="본문 내용을 3줄 내외로 명확하게 요약한 텍스트")
    category: str = Field(description="문서 대분류 (예: 개발/기술, 인공지능, 비즈니스/경제, 뉴스 등)")
    tags: List[str] = Field(description="문서의 핵심 키워드 태그 목록 (최대 5개)")


class AnalysisResult(LLMAnalysisOutput):
    title: str = Field(description="크롤러가 추출한 제목. 제목이 없으면 빈 문자열")

class AnalysisStatus(str, Enum):
    PROCESSING = "PROCESSING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"

# 3. API 응답 스키마
# - 엔드포인트의 즉시 응답(status=PROCESSING, analysis=None)과
#   콜백으로 전송되는 최종 결과(status=SUCCESS/FAILED) 양쪽에 공통으로 사용합니다.
class SummaryResponse(BaseModel):
    bookmark_id: int
    analysis_request_id: UUID
    status: AnalysisStatus
    analysis: Optional[AnalysisResult] = None
