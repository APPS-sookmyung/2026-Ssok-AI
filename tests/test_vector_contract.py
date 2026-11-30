"""삭제·이동 HTTP 계약. DB 의존성을 대체하고 실제 FastAPI 라우터를 호출합니다."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError


class VectorContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "unused-test-key",
                                   "DATABASE_URL": "postgresql+asyncpg://unused@localhost/unused"}):
            from app.api.vectors import router
            from app.db.session import get_session
        self.app = FastAPI()
        self.app.include_router(router)
        self.session = AsyncMock()

        async def test_session():
            yield self.session

        self.app.dependency_overrides[get_session] = test_session
        self.enterContext(patch("app.api.vectors.settings.VECTOR_DELETE_SECRET", SecretStr("vector-test")))
        self.delete = self.enterContext(patch("app.api.vectors.delete_vectors", new_callable=AsyncMock))
        self.move = self.enterContext(patch("app.api.vectors.move_vector", new_callable=AsyncMock, return_value=True))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
            headers={"X-AI-Secret": "vector-test"},
        ))
        self.url = "/api/v1/ai/bookmarks/123"

    async def test_delete_and_repeated_delete_return_empty_204(self):
        for _ in range(2):
            response = await self.client.delete(self.url)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.content, b"")
        self.assertEqual(self.delete.await_count, 2)
        self.delete.assert_awaited_with(self.session, "bookmark", 123)
        self.move.assert_not_called()

    async def test_move_and_repeated_move_return_empty_204(self):
        for _ in range(2):
            response = await self.client.patch(self.url, json={"space_id": 9})
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.content, b"")
        self.move.assert_awaited_with(self.session, 123, 9)
        self.assertEqual(self.move.await_count, 2)
        self.delete.assert_not_called()

    async def test_missing_or_deleted_vector_returns_404(self):
        self.move.return_value = False
        response = await self.client.patch(self.url, json={"space_id": 9})
        self.assertEqual(response.status_code, 404)
        self.delete.assert_not_called()

    async def test_destination_requires_a_positive_json_bigint(self):
        for body in ({}, {"space_id": None}, {"space_id": True}, {"space_id": "9"},
                     {"space_id": 9.0}, {"space_id": 0}, {"space_id": -1}, {"space_id": 2**63},
                     {"space_id": 9, "bookmark_id": 456}, {"space_id": 9, "title": "unexpected"}):
            with self.subTest(body=body):
                response = await self.client.patch(self.url, json=body)
                self.assertEqual(response.status_code, 422)
        self.move.assert_not_called()
        response = await self.client.patch(self.url, json={"space_id": 2**63 - 1})
        self.assertEqual(response.status_code, 204)

    async def test_invalid_bookmark_ids_do_not_touch_database(self):
        for value in ("0", "-1", "true", "1.5", str(2**63)):
            url = "/api/v1/ai/bookmarks/" + value
            self.assertEqual((await self.client.delete(url)).status_code, 422)
            self.assertEqual((await self.client.patch(url, json={"space_id": 9})).status_code, 422)
        self.delete.assert_not_called()
        self.move.assert_not_called()

    async def test_authentication_is_required_for_both_methods(self):
        del self.client.headers["X-AI-Secret"]
        for headers in ({}, {"X-AI-Secret": "incorrect"}):
            self.assertEqual((await self.client.delete(self.url, headers=headers)).status_code, 401)
            self.assertEqual((await self.client.patch(self.url, json={"space_id": 9}, headers=headers)).status_code, 401)
        self.delete.assert_not_called()
        self.move.assert_not_called()

    async def test_missing_secret_fails_closed(self):
        with patch("app.api.vectors.settings.VECTOR_DELETE_SECRET", None):
            self.assertEqual((await self.client.delete(self.url)).status_code, 503)
            self.assertEqual((await self.client.patch(self.url, json={"space_id": 9})).status_code, 503)
        self.delete.assert_not_called()
        self.move.assert_not_called()

    async def test_sql_errors_are_safe_503_and_retry_is_possible(self):
        for method, operation in (("DELETE", self.delete), ("PATCH", self.move)):
            operation.side_effect = SQLAlchemyError("private-database-url")
            options = {"json": {"space_id": 9}} if method == "PATCH" else {}
            with self.assertLogs("app.api.vectors", level="ERROR") as logs:
                response = await self.client.request(method, self.url, **options)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private-database-url", response.text + " ".join(logs.output))
            operation.side_effect = None
            self.assertEqual((await self.client.request(method, self.url, **options)).status_code, 204)

    async def test_locked_operations_time_out_and_can_retry(self):
        async def blocked(*args):
            await asyncio.Event().wait()
        for method, operation in (("DELETE", self.delete), ("PATCH", self.move)):
            operation.side_effect = blocked
            options = {"json": {"space_id": 9}} if method == "PATCH" else {}
            with patch("app.api.vectors.VECTOR_CHANGE_TIMEOUT_SECONDS", 0.01):
                response = await self.client.request(method, self.url, **options)
            self.assertEqual(response.status_code, 504)
            operation.side_effect = None
            self.assertEqual((await self.client.request(method, self.url, **options)).status_code, 204)

    async def test_old_paths_and_missing_id_cannot_delete_a_space(self):
        for url in ("/api/v1/ai/vectors/123", "/api/v1/ai/vectors?space_id=7",
                    "/api/v1/ai/bookmarks", "/api/v1/ai/bookmarks?space_id=7"):
            self.assertEqual((await self.client.delete(url)).status_code, 404)
        self.delete.assert_not_called()

    def test_openapi_exposes_both_methods_on_the_bookmark_path(self):
        schema = self.app.openapi()
        self.assertEqual(set(schema["paths"]), {"/api/v1/ai/bookmarks/{bookmark_id}"})
        self.assertEqual(set(schema["paths"]["/api/v1/ai/bookmarks/{bookmark_id}"]), {"delete", "patch"})
        request = schema["components"]["schemas"]["VectorSpaceUpdate"]
        self.assertEqual(request["required"], ["space_id"])
        self.assertFalse(request["additionalProperties"])
