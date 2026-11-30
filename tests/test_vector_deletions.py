import asyncio
import os
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import State

from app.repositories.content_vectors import ContentVectorRepository
from app.repositories.search import PostgresSearchRepository
from app.repositories.vector_deletions import VectorTargetDeleted, check_vector_target
from app.schemas.embedding import BookmarkContent
from app.services.analysis_completion import save_embedding_and_notify
from app.services.embedding import EmbeddingService
from app.services.retrieval import SearchService


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "TEST_DATABASE_URL is required")
class VectorDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = os.environ["TEST_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
        async_url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        with patch.dict(os.environ, {"DATABASE_URL": async_url, "GOOGLE_API_KEY": "unused-test-key"}):
            from app.config import settings
            from app.db.session import get_session
            from app.main import app

        self.db = await asyncpg.connect(url)
        self.addAsyncCleanup(self.db.close)
        schema = "test_delete_" + uuid4().hex
        await self.db.execute(f'CREATE SCHEMA "{schema}"')
        self.addAsyncCleanup(self.db.execute, f'DROP SCHEMA "{schema}" CASCADE')
        await self.db.execute(f'SET search_path TO "{schema}", public')
        for migration in sorted((Path(__file__).resolve().parents[1] / "sql").glob("[0-9]*.sql")):
            await self.db.execute(migration.read_text(encoding="utf-8"))

        engine = create_async_engine(async_url, connect_args={"server_settings": {"search_path": f"{schema},public"}})
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine)
        self.store = ContentVectorRepository(self.sessions, 768)
        self.vector = [1.0] + [0.0] * 767

        async def test_session():
            async with self.sessions() as session:
                yield session

        self.enterContext(patch.dict(os.environ, {"AI_SERVICE_SECRET": "search-test"}))
        self.enterContext(patch.object(app, "state", State()))
        self.enterContext(patch.dict(app.dependency_overrides, {get_session: test_session}))
        provider = AsyncMock()
        provider.embed_query.return_value = self.vector
        service = SearchService(provider, PostgresSearchRepository(self.sessions), 768)
        self.enterContext(patch.object(app.state, "search_service", service, create=True))
        self.enterContext(patch.object(settings, "VECTOR_DELETE_SECRET", SecretStr("unit-test-only")))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
        ))
        self.headers = {"X-AI-Secret": "unit-test-only"}
        self.url = "/api/v1/ai/bookmarks"

    def content(self, bookmark_id, space_id):
        return BookmarkContent(bookmark_id, space_id, "리액트", "렌더링 요약", ("리액트",),
                               datetime(2026, 11, 14, tzinfo=timezone.utc), uuid4())

    async def seed(self, bookmark_id, space_id):
        content = self.content(bookmark_id, space_id)
        await self.store.register_analysis(bookmark_id, content.analysis_request_id)
        await self.store.upsert(content, self.vector)
        return content

    async def move(self, bookmark_id, space_id, expected=204):
        response = await self.client.patch(self.url + f"/{bookmark_id}",
                                          json={"space_id": space_id}, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text)
        if expected == 204:
            self.assertEqual(response.content, b"")

    async def search(self, space_ids):
        response = await self.client.post("/api/v1/ai/search", json={"query": "리액트", "space_ids": space_ids},
                                          headers={"X-AI-Service-Secret": "search-test"})
        self.assertEqual(response.status_code, 200, response.text)
        return sorted(item["bookmark_id"] for item in response.json()["results"])

    async def delete(self, path):
        response = await self.client.delete(self.url + path, headers=self.headers)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(response.content, b"")

    async def test_per_bookmark_space_deletion_is_scoped_and_idempotent(self):
        for bookmark_id, space_id in [(11, 7), (12, 7), (13, 8)]:
            await self.seed(bookmark_id, space_id)
        await self.delete("/11")
        await self.delete("/11")
        self.assertEqual(await self.search([7, 8]), [12, 13])
        await self.delete("/12")
        await self.delete("/12")
        self.assertEqual(await self.search([7]), [])
        self.assertEqual(await self.search([8]), [13])
        await self.delete("/999")
        await self.delete("/999")
        markers = await self.db.fetch("SELECT scope, target_id FROM vector_deletions ORDER BY scope, target_id")
        self.assertEqual([tuple(row) for row in markers], [("bookmark", 11), ("bookmark", 12), ("bookmark", 999)])

    async def test_authentication_and_invalid_ids_leave_data_intact(self):
        await self.seed(11, 7)
        for path in ["/11", "/12"]:
            for headers in [{}, {"X-AI-Secret": "incorrect"}]:
                response = await self.client.delete(self.url + path, headers=headers)
                self.assertEqual(response.status_code, 401)
        with patch("app.api.vectors.settings.VECTOR_DELETE_SECRET", None):
            response = await self.client.delete(self.url + "/11", headers=self.headers)
            self.assertEqual(response.status_code, 503)
        for path in ["/0", "/-1", f"/{2**63}", "/true"]:
            response = await self.client.delete(self.url + path, headers=self.headers)
            self.assertEqual(response.status_code, 422)
        self.assertEqual(await self.search([7]), [11])
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM vector_deletions"), 0)

    async def test_delete_during_first_embedding_prevents_reinsertion(self):
        for bookmark_id, space_id, path in [(21, 7, "/21"), (22, 8, "/22")]:
            with self.subTest(path=path):
                entered, resume = asyncio.Event(), asyncio.Event()

                async def embed_document(_text):
                    entered.set()
                    await resume.wait()
                    return self.vector

                provider, notify = AsyncMock(), AsyncMock()
                provider.embed_document.side_effect = embed_document
                content = self.content(bookmark_id, space_id)
                await self.store.register_analysis(bookmark_id, content.analysis_request_id)
                async with asyncio.TaskGroup() as jobs:
                    pending = jobs.create_task(save_embedding_and_notify(
                        build_content=lambda: content,
                        embedding_service=EmbeddingService(provider, self.store, 768), notify=notify,
                    ))
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    await self.delete(path)
                    resume.set()
                self.assertFalse(pending.result())
                notify.assert_awaited_once_with()
                self.assertEqual(await self.search([space_id]), [])

    async def test_delete_waits_for_writer_and_removes_committed_row(self):
        await self.seed(31, 7)
        async with asyncio.TaskGroup() as jobs:
            async with self.sessions.begin() as writer:
                await check_vector_target(writer, 31, 7)
                await writer.execute(text("UPDATE content_vectors SET title = '수정' WHERE bookmark_id = 31"))
                jobs.create_task(self.delete("/31"))
                async with asyncio.timeout(5):
                    while not await self.db.fetchval("""
                        SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
                                       AND objid = 31 AND NOT granted)
                    """):
                        await asyncio.sleep(0.01)
        self.assertEqual(await self.search([7]), [])

    async def test_locked_delete_times_out_without_changes_and_can_retry(self):
        await self.seed(51, 7)
        async with self.sessions.begin() as writer:
            await check_vector_target(writer, 51, 7)
            with patch("app.api.vectors.VECTOR_CHANGE_TIMEOUT_SECONDS", 0.1):
                response = await self.client.delete(self.url + "/51", headers=self.headers)
            self.assertEqual(response.status_code, 504)
        self.assertEqual(await self.search([7]), [51])
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM vector_deletions"), 0)
        await self.delete("/51")
        self.assertEqual(await self.search([7]), [])

    async def test_failed_delete_rolls_back_marker_and_can_retry(self):
        await self.seed(41, 7)
        await self.db.execute("CREATE TABLE held_bookmark (id bigint REFERENCES content_vectors(bookmark_id))")
        await self.db.execute("INSERT INTO held_bookmark VALUES (41)")
        response = await self.client.delete(self.url + "/41", headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(await self.search([7]), [41])
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM vector_deletions"), 0)
        await self.db.execute("DELETE FROM held_bookmark WHERE id = 41")
        await self.delete("/41")
        self.assertEqual(await self.search([7]), [])

    async def test_move_preserves_vector_and_metadata_and_changes_search_scope(self):
        await self.seed(123, 7)
        await self.seed(124, 7)
        before = await self.db.fetchrow("SELECT *, embedding::text AS vector_text FROM content_vectors WHERE bookmark_id=123")
        await self.move(123, 9)
        after = await self.db.fetchrow("SELECT *, embedding::text AS vector_text FROM content_vectors WHERE bookmark_id=123")
        for key in ("title", "summary", "saved_at", "created_at", "vector_text"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["space_id"], 9)
        self.assertEqual(await self.search([7]), [124])
        self.assertEqual(await self.search([9]), [123])
        await self.move(123, 9)
        repeated = await self.db.fetchrow("SELECT *, embedding::text AS vector_text FROM content_vectors WHERE bookmark_id=123")
        self.assertEqual(repeated, after)

    async def test_missing_move_can_be_retried_after_first_analysis(self):
        content = self.content(61, 7)
        await self.store.register_analysis(61, content.analysis_request_id)
        await self.move(61, 9, expected=404)
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM content_vectors"), 0)
        await self.store.upsert(content, self.vector)
        # 명세대로 Spring이 분석 콜백을 받은 뒤 현재 위치로 다시 PATCH합니다.
        await self.move(61, 9)
        self.assertEqual(await self.search([7]), [])
        self.assertEqual(await self.search([9]), [61])

    async def test_move_during_reanalysis_cannot_be_undone_by_late_save(self):
        original = await self.seed(62, 7)
        content = replace(original, title="새 분석 결과", analysis_request_id=uuid4())
        await self.store.register_analysis(62, content.analysis_request_id)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def embed_document(_text):
            entered.set()
            await resume.wait()
            return self.vector

        provider, notify = AsyncMock(), AsyncMock()
        provider.embed_document.side_effect = embed_document
        async with asyncio.TaskGroup() as jobs:
            pending = jobs.create_task(save_embedding_and_notify(
                build_content=lambda: content,
                embedding_service=EmbeddingService(provider, self.store, 768), notify=notify))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                await self.move(62, 9)
            finally:
                resume.set()
        self.assertTrue(pending.result())
        notify.assert_awaited_once_with()
        self.assertEqual(await self.search([7]), [])
        self.assertEqual(await self.search([9]), [62])
        row = await self.db.fetchrow("SELECT title, saved_at FROM content_vectors WHERE bookmark_id=62")
        self.assertEqual((row["title"], row["saved_at"]), (content.title, original.saved_at))

    async def test_delete_wins_over_move_and_late_analysis(self):
        for bookmark_id, move_first in ((71, True), (72, False)):
            content = await self.seed(bookmark_id, 7)
            if move_first:
                await self.move(bookmark_id, 9)
            await self.delete(f"/{bookmark_id}")
            await self.move(bookmark_id, 9, expected=404)
            content = replace(content, analysis_request_id=uuid4())
            await self.store.register_analysis(bookmark_id, content.analysis_request_id)
            with self.assertRaises(VectorTargetDeleted):
                await self.store.upsert(content, self.vector)
        self.assertEqual(await self.search([7, 9]), [])

    async def test_move_waits_for_in_progress_writer_then_updates_its_result(self):
        await self.seed(81, 7)
        async with asyncio.TaskGroup() as jobs:
            async with self.sessions.begin() as writer:
                await check_vector_target(writer, 81, 7)
                await writer.execute(text("UPDATE content_vectors SET title='새 요약 제목' WHERE bookmark_id=81"))
                jobs.create_task(self.move(81, 9))
                async with asyncio.timeout(5):
                    while not await self.db.fetchval("""
                        SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory'
                                       AND objid=81 AND NOT granted)
                    """):
                        await asyncio.sleep(0.01)
        self.assertEqual(await self.search([7]), [])
        self.assertEqual(await self.search([9]), [81])
        self.assertEqual(await self.db.fetchval("SELECT title FROM content_vectors WHERE bookmark_id=81"), "새 요약 제목")

    async def test_delete_waits_for_in_progress_move_then_removes_it(self):
        await self.seed(82, 7)
        async with asyncio.TaskGroup() as jobs:
            async with self.sessions.begin() as mover:
                await check_vector_target(mover, 82, 9, moving=True)
                await mover.execute(text("UPDATE content_vectors SET space_id=9 WHERE bookmark_id=82"))
                jobs.create_task(self.delete("/82"))
                async with asyncio.timeout(5):
                    while not await self.db.fetchval("""
                        SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory'
                                       AND objid=82 AND NOT granted)
                    """):
                        await asyncio.sleep(0.01)
        self.assertEqual(await self.search([7, 9]), [])
        await self.move(82, 7, expected=404)

    async def test_locked_move_times_out_without_changes_then_retries(self):
        await self.seed(83, 7)
        async with self.sessions.begin() as writer:
            await check_vector_target(writer, 83, 7)
            with patch("app.api.vectors.VECTOR_CHANGE_TIMEOUT_SECONDS", 0.1):
                response = await self.client.patch(self.url + "/83", json={"space_id": 9}, headers=self.headers)
            self.assertEqual(response.status_code, 504)
        self.assertEqual(await self.search([7]), [83])
        await self.move(83, 9)
        self.assertEqual(await self.search([9]), [83])

    async def test_failed_move_rolls_back_and_can_retry(self):
        await self.seed(84, 7)
        await self.db.execute("ALTER TABLE content_vectors ADD CONSTRAINT allowed_space CHECK (space_id <> 9)")
        response = await self.client.patch(self.url + "/84", json={"space_id": 9}, headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(await self.search([7]), [84])
        await self.db.execute("ALTER TABLE content_vectors DROP CONSTRAINT allowed_space")
        await self.move(84, 9)
        self.assertEqual(await self.search([9]), [84])

    async def test_legacy_space_deletion_markers_block_source_and_destination(self):
        source = await self.seed(91, 7)
        await self.seed(92, 8)
        await self.db.execute("INSERT INTO vector_deletions (scope, target_id) VALUES ('space', 7)")
        await self.move(91, 8, expected=404)
        await self.move(92, 7, expected=404)
        with self.assertRaises(VectorTargetDeleted):
            await self.store.upsert(replace(source, space_id=8), self.vector)
        rows = await self.db.fetch("SELECT bookmark_id, space_id FROM content_vectors ORDER BY bookmark_id")
        self.assertEqual([tuple(row) for row in rows], [(91, 7), (92, 8)])
