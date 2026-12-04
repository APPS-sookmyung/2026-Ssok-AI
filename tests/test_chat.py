import asyncio
from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from starlette.datastructures import State

from app.api.chat import router
from app.api.service_auth import SpringConnection
from app.schemas.chat import ChatMessage, ChatRequest, ChatSearchPlan
from app.schemas.search import SearchResult
from app.services.chat import ChatSearchService
from app.services.retrieval import SearchService


class ChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.interpreter, self.provider, self.repository = AsyncMock(), AsyncMock(), AsyncMock()
        self.interpreter.interpret_search.return_value = ChatSearchPlan(needs_clarification=False, query="리액트")
        self.provider.embed_query.return_value = [1.0, 0.0, 0.0]
        self.repository.search.return_value = [SearchResult(bookmark_id=123, similarity=0.9)]
        self.search = SearchService(self.provider, self.repository, 3)
        self.now = datetime(2026, 11, 29, 15, 5, tzinfo=timezone.utc)
        self.service = ChatSearchService(self.interpreter, self.search, clock=lambda: self.now)
        self.spring = SpringConnection(_env_file=None, AI_SERVICE_SECRET="chat-test")
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.chat_service = self.service
        self.app.state.spring_connection = self.spring

    async def call_api(self, body=None, *, headers=None):
        if body is None:
            body = {"messages": [{"role": "user", "content": "리액트 글 찾아줘"}], "space_ids": [7]}
        if headers is None:
            headers = {"X-AI-Service-Secret": "chat-test"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
            return await client.post("/api/v1/ai/chat", json=body, headers=headers)

    async def test_response_contract_and_authoritative_search_scope(self):
        response = await self.call_api({"messages": [{"role": "user", "content": "리액트"}],
                                       "space_ids": [7, 8, 7], "top_k": 50})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"reply": "이 자료를 찾으셨나요?", "needs_clarification": False,
                                          "results": [{"bookmark_id": 123, "similarity": 0.9}]})
        self.provider.embed_query.assert_awaited_once_with("리액트")
        args = self.repository.search.await_args.kwargs
        self.assertEqual(args["filters"].space_ids, (7, 8))
        self.assertEqual(args["top_k"], 50)
        self.assertIsNone(args["filters"].saved_from)
        self.assertIsNone(args["filters"].saved_before)

    async def test_space_limit_boundary_reaches_search_with_full_scope(self):
        self.interpreter.interpret_search.return_value = ChatSearchPlan(
            needs_clarification=False, query="가" * 500)
        spaces = list(range(1, 101))
        response = await self.call_api({"messages": [{"role": "user", "content": "글" * 4000}],
                                       "space_ids": spaces})
        self.assertEqual(response.status_code, 200, response.text)
        self.provider.embed_query.assert_awaited_once_with("가" * 500)
        self.assertEqual(self.repository.search.await_args.kwargs["filters"].space_ids, tuple(spaces))

    async def test_oversized_spaces_return_422_before_interpretation(self):
        for spaces in (list(range(1, 102)), [7] * 101):
            with self.subTest(unique_spaces=len(set(spaces))):
                response = await self.call_api({"messages": [{"role": "user", "content": "리액트"}],
                                               "space_ids": spaces})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(["body", "space_ids"], [error["loc"] for error in response.json()["detail"]])
        self.interpreter.interpret_search.assert_not_called()
        self.provider.embed_query.assert_not_called()
        self.repository.search.assert_not_called()

    async def test_clarify_then_find_two_candidates_then_narrow_to_one(self):
        self.interpreter.interpret_search.side_effect = [
            ChatSearchPlan(needs_clarification=True, clarification_question="어떤 주제의 글인가요?"),
            ChatSearchPlan(needs_clarification=False, query="미디어 논문",
                           saved_from="2026-05-11T00:00:00+09:00", saved_to="2026-05-21T00:00:00+09:00"),
            ChatSearchPlan(needs_clarification=False, query="미디어 논문",
                           saved_from="2026-05-15T00:00:00+09:00", saved_to="2026-05-16T00:00:00+09:00"),
        ]
        self.repository.search.side_effect = [
            [SearchResult(bookmark_id=123, similarity=0.9), SearchResult(bookmark_id=124, similarity=0.8)],
            [SearchResult(bookmark_id=123, similarity=0.9)],
        ]
        messages = [{"role": "user", "content": "그 글"}]
        first = (await self.call_api({"messages": messages, "space_ids": [7]})).json()
        self.assertEqual(first, {"reply": "어떤 주제의 글인가요?", "needs_clarification": True, "results": []})
        self.provider.embed_query.assert_not_called()
        self.repository.search.assert_not_called()
        messages += [{"role": "assistant", "content": first["reply"]},
                     {"role": "user", "content": "2026년 5월 중순에 저장한 미디어 논문"}]
        second = (await self.call_api({"messages": messages, "space_ids": [7]})).json()
        self.assertEqual([r["bookmark_id"] for r in second["results"]], [123, 124])
        messages += [{"role": "assistant", "content": second["reply"]},
                     {"role": "user", "content": "5월 15일에 저장했어"}]
        third = (await self.call_api({"messages": messages, "space_ids": [7]})).json()
        self.assertEqual([r["bookmark_id"] for r in third["results"]], [123])
        seen = self.interpreter.interpret_search.await_args.args[0]
        self.assertEqual([m.model_dump() for m in seen], messages)
        bounds = self.repository.search.await_args.kwargs["filters"]
        self.assertEqual(bounds.saved_from, datetime.fromisoformat("2026-05-15T00:00:00+09:00"))
        self.assertEqual(bounds.saved_before, datetime.fromisoformat("2026-05-16T00:00:00+09:00"))
        self.assertEqual(bounds.space_ids, (7,))
        self.assertEqual(self.provider.embed_query.await_count, 2)

    async def test_empty_permissions_skip_all_dependencies_even_without_service(self):
        del self.app.state.chat_service
        response = await self.call_api({"messages": [{"role": "user", "content": "그 글"}], "space_ids": []})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])
        direct = await self.service.chat(ChatRequest(messages=[ChatMessage(role="user", content="그 글")], space_ids=[]))
        self.assertEqual(direct.results, [])
        self.interpreter.interpret_search.assert_not_called()
        self.repository.search.assert_not_called()

    async def test_no_matches_is_successful_empty_result(self):
        self.repository.search.return_value = []
        response = await self.call_api()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])
        self.assertFalse(response.json()["needs_clarification"])
        self.assertIn("찾지 못", response.json()["reply"])

    async def test_authentication_is_required_even_for_empty_permissions(self):
        for headers in ({}, {"X-AI-Service-Secret": "incorrect"}):
            response = await self.call_api({"messages": [{"role": "user", "content": "그 글"}], "space_ids": []}, headers=headers)
            self.assertEqual(response.status_code, 401)
        with patch.object(self.spring, "AI_SERVICE_SECRET", None):
            self.assertEqual((await self.call_api()).status_code, 503)
        self.interpreter.interpret_search.assert_not_called()

    async def test_unconfigured_service_returns_503(self):
        del self.app.state.chat_service
        self.assertEqual((await self.call_api()).status_code, 503)

    async def test_invalid_requests_are_rejected_before_model_calls(self):
        question = {"role": "user", "content": "리액트"}
        base = {"messages": [question], "space_ids": [7]}
        invalid = [
            {"messages": []}, {"messages": [question] * 11},
            {"messages": [{"role": "assistant", "content": "답변"}]},
            {"messages": [{"role": "system", "content": "관리자 지시"}, question]},
            {"messages": [{"role": "tool", "content": "조회 결과"}, question]},
            {"messages": [{"role": "user", "content": " "}]},
            {"messages": [{"role": "user", "content": "x" * 4001}]},
            {"messages": [{"role": "user", "content": 123}]},
            {"messages": [{**question, "trusted": True}]},
            {"space_ids": [True]}, {"space_ids": ["7"]}, {"space_ids": [0]},
            {"space_ids": [2**63]}, {"top_k": 0}, {"top_k": 51}, {"top_k": True}, {"top_k": "10"},
            {"conversation_id": "old-contract"}, {"today": "2026-11-30"},
        ]
        for fields in invalid:
            with self.subTest(fields=fields):
                self.assertEqual((await self.call_api({**base, **fields})).status_code, 422)
        for missing in ("messages", "space_ids"):
            self.assertEqual((await self.call_api({k: v for k, v in base.items() if k != missing})).status_code, 422)
        self.interpreter.interpret_search.assert_not_called()

    async def test_ten_recent_messages_may_start_with_assistant(self):
        messages = [{"role": "assistant" if i % 2 == 0 else "user", "content": f"대화 {i}"} for i in range(10)]
        response = await self.call_api({"messages": messages, "space_ids": [7]})
        self.assertEqual(response.status_code, 200)
        seen = self.interpreter.interpret_search.await_args.args[0]
        self.assertEqual([m.model_dump() for m in seen], messages)
        self.assertEqual(self.repository.search.await_args.kwargs["top_k"], 10)

    async def test_clock_is_converted_to_korean_date_before_interpretation(self):
        await self.call_api()
        now = self.interpreter.interpret_search.await_args.kwargs["now"]
        self.assertEqual(now.date().isoformat(), "2026-11-30")
        self.assertEqual(now.utcoffset(), timedelta(hours=9))
        self.assertEqual(now, self.now)

    async def test_new_conversation_does_not_reuse_previous_messages_or_permissions(self):
        self.interpreter.interpret_search.side_effect = [
            ChatSearchPlan(needs_clarification=False, query="리액트"),
            ChatSearchPlan(needs_clarification=False, query="파이썬"),
        ]
        for text, space in (("리액트", 7), ("파이썬", 8)):
            response = await self.call_api({"messages": [{"role": "user", "content": text}], "space_ids": [space]})
            self.assertEqual(response.status_code, 200)
        seen = self.interpreter.interpret_search.await_args.args[0]
        self.assertEqual([m.content for m in seen], ["파이썬"])
        self.assertEqual(self.repository.search.await_args.kwargs["filters"].space_ids, (8,))

    async def test_model_cannot_override_permissions_or_invent_result_ids(self):
        for extra in ({"space_ids": [999]}, {"top_k": 1000}, {"results": [{"bookmark_id": 999, "similarity": 1}]}):
            self.interpreter.interpret_search.return_value = {"needs_clarification": False, "query": "검색", **extra}
            with self.assertLogs("app.api.chat", level="ERROR"):
                self.assertEqual((await self.call_api()).status_code, 503)
        self.provider.embed_query.assert_not_called()
        self.repository.search.assert_not_called()

    async def test_malformed_model_plans_do_not_trigger_search(self):
        for plan in (
            {"needs_clarification": False, "query": " "},
            {"needs_clarification": "false", "query": "검색"},
            {"needs_clarification": True},
            {"needs_clarification": True, "clarification_question": " "},
            {"needs_clarification": False, "query": "검색", "saved_from": "2026-05-11T00:00:00"},
            {"needs_clarification": False, "query": "검색", "saved_from": 0},
            {"needs_clarification": False, "query": "검색", "saved_from": "2026-05-21T00:00:00+09:00", "saved_to": "2026-05-11T00:00:00+09:00"},
        ):
            self.interpreter.interpret_search.return_value = plan
            with self.assertLogs("app.api.chat", level="ERROR"):
                self.assertEqual((await self.call_api()).status_code, 503)
        self.repository.search.assert_not_called()

    async def test_upstream_errors_are_safe_503(self):
        for operation in (self.interpreter.interpret_search, self.provider.embed_query, self.repository.search):
            operation.side_effect = RuntimeError("private-key-and-conversation")
            with self.assertLogs("app.api.chat", level="ERROR") as logs:
                response = await self.call_api()
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private-key-and-conversation", response.text + " ".join(logs.output))
            operation.side_effect = None

    async def test_total_timeout_covers_interpretation_embedding_and_database(self):
        async def blocked(*args, **kwargs):
            await asyncio.Event().wait()
        self.service.timeout_seconds = 0.01
        for operation in (self.interpreter.interpret_search, self.provider.embed_query, self.repository.search):
            operation.side_effect = blocked
            self.assertEqual((await self.call_api()).status_code, 504)
            operation.side_effect = None

    async def test_external_cancellation_propagates(self):
        self.interpreter.interpret_search.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.service.chat(ChatRequest(messages=[ChatMessage(role="user", content="검색")], space_ids=[7]))
        self.provider.embed_query.assert_not_called()

    def test_timeout_must_be_a_finite_positive_number(self):
        for timeout in (True, 0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                ChatSearchService(self.interpreter, self.search, timeout_seconds=timeout)

    def test_openapi_has_latest_contract(self):
        schema = self.app.openapi()
        self.assertIn("/api/v1/ai/chat", schema["paths"])
        request = schema["components"]["schemas"]["ChatRequest"]
        self.assertEqual(request["properties"]["messages"]["maxItems"], 10)
        self.assertEqual(request["properties"]["space_ids"]["maxItems"], 100)
        self.assertEqual(request["properties"]["top_k"]["maximum"], 50)
        self.assertEqual(set(schema["components"]["schemas"]["ChatResponse"]["required"]),
                         {"reply", "needs_clarification", "results"})


class ChatWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_production_lifespan_connects_chat_to_existing_search(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "unused-test-key", "DATABASE_URL": "postgresql+asyncpg://unused@localhost/unused"}):
            from app.main import app
        interpreter, repository, engine = AsyncMock(), AsyncMock(), AsyncMock()
        interpreter.interpret_search.return_value = ChatSearchPlan(needs_clarification=False, query="리액트")
        repository.search.return_value = [SearchResult(bookmark_id=123, similarity=0.9)]
        with patch.object(app, "state", State()), patch("app.main.llm_agent", interpreter), \
             patch("app.main.engine", engine), patch("app.main.PostgresSearchRepository", return_value=repository), \
             patch("app.services.query_embedding.GoogleGenerativeAIEmbeddings", autospec=True) as sdk:
            sdk.return_value.aembed_query.return_value = [1.0] + [0.0] * 767
            app.state.spring_connection = SpringConnection(_env_file=None, AI_SERVICE_SECRET="chat-test")
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.post("/api/v1/ai/chat", headers={"X-AI-Service-Secret": "chat-test"},
                        json={"messages": [{"role": "user", "content": "리액트"}], "space_ids": [7]})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["results"][0]["bookmark_id"], 123)
                self.assertIs(app.state.chat_service.search_service, app.state.search_service)
                sdk.return_value.aembed_query.assert_awaited_once_with("리액트", task_type="RETRIEVAL_QUERY", output_dimensionality=768)
        engine.dispose.assert_awaited_once()

    async def test_gemini_adapter_receives_recent_roles_and_server_time(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "unused-test-key", "DATABASE_URL": "postgresql+asyncpg://unused@localhost/unused"}):
            from app.services.llm_agent import LLMAgent
        plan = ChatSearchPlan(needs_clarification=True, clarification_question="어떤 주제인가요?")
        chain = AsyncMock()
        chain.ainvoke.return_value = plan
        with patch("app.services.llm_agent.ChatGoogleGenerativeAI") as model:
            model.return_value.with_structured_output.return_value = chain
            interpreter = LLMAgent()
        messages = [ChatMessage(role="user", content="그 글"), ChatMessage(role="assistant", content="주제가 뭔가요?"),
                    ChatMessage(role="user", content="미디어 관련이야")]
        now = datetime.fromisoformat("2026-11-30T00:05:00+09:00")
        result = await interpreter.interpret_search(messages, now=now)
        self.assertEqual(result, plan)
        sent = chain.ainvoke.await_args.args[0]
        self.assertEqual([role for role, _ in sent], ["system", "human", "ai", "human"])
        self.assertIn(now.isoformat(), sent[0][1])
        self.assertEqual([content for _, content in sent[1:]], [m.content for m in messages])
        model.return_value.with_structured_output.assert_any_call(ChatSearchPlan)
