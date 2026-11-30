"""실제 분석 라우터의 새 계약. 외부 모델·HTTP·저장소는 대체합니다."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import ValidationError

from app.api.service_auth import SpringConnection
from app.schemas.llm_output import LLMAnalysisOutput
from app.services.embedding import EmbeddingService


BODY = {
    "bookmark_id": 123,
    "url": "https://example.org/react",
    "space_id": 7,
    "saved_at": "2026-11-23T10:15:30.120+09:00",
    "callback_url": "https://spring.example.org/api/v1/bookmarks/ai-result",
    "analysis_request_id": "4f1c2b0e-8a1d-4c55-9a77-2f0c1e6b9d3a",
}


class AnalysisContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {
            "GOOGLE_API_KEY": "unused-test-key",
            "DATABASE_URL": "postgresql+asyncpg://unused@localhost/unused",
        }):
            from app.routes import router
        self.app = FastAPI()
        self.app.include_router(router)
        self.spring = SpringConnection(
            _env_file=None, AI_SERVICE_SECRET="spring-test",
            SPRING_CALLBACK_BASE_URL="https://spring.example.org",
            AI_CALLBACK_SECRET="callback-test",
        )
        self.app.state.spring_connection = self.spring
        self.provider, self.store = AsyncMock(), AsyncMock()
        self.provider.embed_document.return_value = [1.0, 0.0, 0.0]
        self.app.state.embedding_service = EmbeddingService(self.provider, self.store, 3)
        self.scrape = self.enterContext(patch("app.routes.WebScraper.extract_content",
            return_value=("리액트 비교", "리액트 버전별 렌더링 동작과 컴포넌트 업데이트 시점을 구체적인 예제로 비교합니다.")))
        self.summary = self.enterContext(patch("app.routes.llm_agent.summarize_and_tag",
            new_callable=AsyncMock, return_value=LLMAnalysisOutput(summary="요약", category="개발", tags=["React"])))
        self.callback = self.enterContext(patch("app.routes.requests.post"))
        self.callback.return_value.status_code = 200
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
            headers={"X-AI-Service-Secret": "spring-test"},
        ))

    async def analyze(self, **changes):
        return await self.client.post("/api/v1/ai/analyze", json={**BODY, **changes})

    async def test_success_identity_nested_title_and_storage(self):
        response = await self.analyze()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json(), {"bookmark_id": 123,
            "analysis_request_id": BODY["analysis_request_id"], "status": "PROCESSING"})
        self.store.register_analysis.assert_awaited_once_with(123, UUID(BODY["analysis_request_id"]))
        self.store.upsert.assert_awaited_once()
        content, vector = self.store.upsert.await_args.args
        self.assertEqual((content.space_id, content.analysis_request_id), (7, UUID(BODY["analysis_request_id"])))
        self.assertEqual(vector, (1.0, 0.0, 0.0))
        self.callback.assert_called_once_with(BODY["callback_url"],
            json={"bookmark_id": 123, "analysis_request_id": BODY["analysis_request_id"],
                  "status": "SUCCESS", "analysis": {"title": "리액트 비교", "summary": "요약",
                                                        "category": "개발", "tags": ["React"]}},
            headers={"X-AI-Callback-Secret": "callback-test"}, timeout=10, allow_redirects=False)

    async def test_failure_paths_echo_the_same_request_id(self):
        for failure in ("scraper", "empty_body", "summary"):
            with self.subTest(failure=failure):
                self.callback.reset_mock()
                self.scrape.side_effect = RuntimeError("private") if failure == "scraper" else None
                self.scrape.return_value = ("title", "short" if failure == "empty_body" else "body" * 20)
                self.summary.side_effect = RuntimeError("private") if failure == "summary" else None
                response = await self.analyze()
                self.assertEqual(response.status_code, 202)
                self.assertEqual(self.callback.call_args.kwargs["json"], {
                    "bookmark_id": 123, "analysis_request_id": BODY["analysis_request_id"], "status": "FAILED"})
        self.store.upsert.assert_not_called()

    async def test_old_or_null_requests_do_not_start_work(self):
        for name in ("space_id", "saved_at", "analysis_request_id"):
            for missing in (True, False):
                body = dict(BODY)
                if missing:
                    del body[name]
                else:
                    body[name] = None
                response = await self.client.post("/api/v1/ai/analyze", json=body)
                self.assertEqual(response.status_code, 422)
        self.store.register_analysis.assert_not_called()
        self.scrape.assert_not_called()
        self.callback.assert_not_called()

    async def test_only_exact_configured_callback_is_accepted(self):
        for target in (BODY["callback_url"] + "/other", BODY["callback_url"] + "?x=1",
                       "https://spring.example.org:444/api/v1/bookmarks/ai-result",
                       "https://other.example.org/api/v1/bookmarks/ai-result",
                       "https://user@spring.example.org/api/v1/bookmarks/ai-result"):
            with self.subTest(target=target):
                self.assertEqual((await self.analyze(callback_url=target)).status_code, 422)
        self.store.register_analysis.assert_not_called()
        self.callback.assert_not_called()

    async def test_missing_settings_and_service_fail_before_work(self):
        for name in ("SPRING_CALLBACK_BASE_URL", "AI_CALLBACK_SECRET", "AI_SERVICE_SECRET"):
            with patch.object(self.spring, name, None):
                self.assertEqual((await self.analyze()).status_code, 503)
        del self.app.state.embedding_service
        self.assertEqual((await self.analyze()).status_code, 503)
        self.store.register_analysis.assert_not_called()
        self.callback.assert_not_called()

    async def test_request_authentication_is_required(self):
        del self.client.headers["X-AI-Service-Secret"]
        self.assertEqual((await self.analyze()).status_code, 401)
        self.client.headers["X-AI-Service-Secret"] = "incorrect"
        self.assertEqual((await self.analyze()).status_code, 401)
        self.store.register_analysis.assert_not_called()

    async def test_registration_failure_returns_503_without_background_work(self):
        self.store.register_analysis.side_effect = RuntimeError("private-database-url")
        with self.assertLogs("app.routes", level="ERROR") as logs:
            response = await self.analyze()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-database-url", response.text + " ".join(logs.output))
        self.scrape.assert_not_called()
        self.callback.assert_not_called()

    async def test_registration_timeout_returns_504_without_background_work(self):
        async def blocked(*args):
            await asyncio.Event().wait()
        self.store.register_analysis.side_effect = blocked
        with patch("app.routes.ANALYSIS_REGISTRATION_TIMEOUT_SECONDS", 0.01):
            self.assertEqual((await self.analyze()).status_code, 504)
        self.scrape.assert_not_called()
        self.callback.assert_not_called()

    async def test_embedding_failure_still_sends_summary_success(self):
        self.provider.embed_document.side_effect = RuntimeError("embedding failed")
        self.assertEqual((await self.analyze()).status_code, 202)
        self.assertEqual(self.callback.call_args.kwargs["json"]["status"], "SUCCESS")
        self.store.upsert.assert_not_called()

    async def test_absent_title_stays_empty_inside_analysis(self):
        self.scrape.return_value = ("", "body" * 20)
        self.assertEqual((await self.analyze()).status_code, 202)
        payload = self.callback.call_args.kwargs["json"]
        self.assertEqual(payload["analysis"]["title"], "")
        self.assertNotIn("title", payload)
        self.assertNotIn("제목:", self.provider.embed_document.await_args.args[0])

    async def test_callback_5xx_retries_keep_request_identity(self):
        from requests import ConnectionError, Response
        unavailable, ok = Response(), Response()
        unavailable.status_code, ok.status_code = 503, 200
        self.callback.side_effect = [ConnectionError("offline"), unavailable, ok]
        with patch("app.routes.CALLBACK_RETRY_DELAYS_SECONDS", (0, 0)):
            self.assertEqual((await self.analyze()).status_code, 202)
        self.assertEqual(self.callback.call_count, 3)
        for call in self.callback.call_args_list:
            self.assertEqual(call.kwargs["json"]["analysis_request_id"], BODY["analysis_request_id"])
            self.assertFalse(call.kwargs["allow_redirects"])

    async def test_callback_4xx_and_redirects_do_not_retry(self):
        for status in (301, 400, 401, 404):
            self.callback.reset_mock()
            self.callback.return_value.status_code = status
            self.assertEqual((await self.analyze()).status_code, 202)
            self.callback.assert_called_once()

    def test_callback_base_rejects_credentials_paths_queries_and_fragments(self):
        for value in ("https://user:password@spring.example.org", "https://spring.example.org/other",
                      "https://spring.example.org?key=value", "https://spring.example.org#fragment"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                SpringConnection(_env_file=None, SPRING_CALLBACK_BASE_URL=value)

    def test_openapi_marks_new_fields_required(self):
        schemas = self.app.openapi()["components"]["schemas"]
        self.assertEqual(set(schemas["SummaryRequest"]["required"]), set(BODY))
        self.assertIn("analysis_request_id", schemas["SummaryResponse"]["required"])
        self.assertNotIn("title", schemas["SummaryResponse"]["properties"])
        self.assertIn("title", schemas["AnalysisResult"]["required"])
