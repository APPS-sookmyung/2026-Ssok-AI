import asyncio
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.repositories.content_vectors import ContentVectorRepository, SupersededAnalysisError
from app.schemas.embedding import BookmarkContent
from app.services.embedding import EmbeddingService
from app.services.analysis_completion import save_embedding_and_notify


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "TEST_DATABASE_URL is required")
class VectorStorageTests(unittest.IsolatedAsyncioTestCase):
    schema_files = ("content_vectors_metadata.sql",)

    async def asyncSetUp(self):
        url = os.environ["TEST_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
        self.connection = await asyncpg.connect(url)
        self.schema = "test_vector_storage_" + uuid4().hex
        await self.connection.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.cleanup)
        await self.connection.execute(f'SET search_path TO "{self.schema}", public')
        for filename in self.schema_files:
            fixture = Path(__file__).parent / "fixtures" / filename
            await self.connection.execute(fixture.read_text(encoding="utf-8"))
            if filename == "content_vectors_before_metadata.sql":
                await self.connection.execute(
                    "INSERT INTO content_vectors (bookmark_id, space_id, embedding) "
                    "VALUES (999, 7, $1::text::vector)",
                    "[" + ",".join(["1"] + ["0"] * 767) + "]",
                )
        for name in ("003_vector_deletions.sql", "004_track_analysis_requests.sql"):
            migration = Path(__file__).resolve().parents[1] / "sql" / name
            await self.connection.execute(migration.read_text())
            await self.connection.execute(migration.read_text())
        self.engine = create_async_engine(
            url.replace("postgresql://", "postgresql+asyncpg://", 1),
            connect_args={"server_settings": {"search_path": f"{self.schema},public"}},
        )
        self.store = ContentVectorRepository(async_sessionmaker(self.engine), 768)
        self.content = BookmarkContent(123, 7, "원래 제목", "원래 요약", ("태그",),
                                       datetime(2026, 1, 1, tzinfo=timezone.utc), uuid4())
        await self.store.register_analysis(123, self.content.analysis_request_id)
        self.vector = [1.0] + [0.0] * 767

    async def cleanup(self):
        if hasattr(self, "engine"):
            await self.engine.dispose()
        await self.connection.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.connection.close()

    async def row(self):
        return await self.connection.fetchrow("SELECT *, embedding::text AS vector_text FROM content_vectors WHERE bookmark_id = 123")

    async def test_insert_and_update(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        changed = replace(self.content, space_id=9, title="새 제목", summary="새 요약",
                          saved_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
        await self.store.upsert(changed, [0.0, 1.0] + [0.0] * 766)
        after = await self.row()
        self.assertEqual(await self.connection.fetchval("SELECT count(*) FROM content_vectors WHERE bookmark_id = 123"), 1)
        self.assertEqual((after["space_id"], after["title"], after["summary"], after["saved_at"]),
                         (self.content.space_id, changed.title, changed.summary, self.content.saved_at))
        self.assertEqual(after["created_at"], before["created_at"])
        self.assertGreater(after["updated_at"], before["updated_at"])
        self.assertNotEqual(after["vector_text"], before["vector_text"])

    async def test_generation_failure_preserves_existing_row(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        provider = AsyncMock()
        provider.embed_document.side_effect = RuntimeError("generation failed")
        with self.assertRaises(RuntimeError):
            await EmbeddingService(provider, self.store, 768).save(replace(self.content, title="새 제목"))
        self.assertEqual(await self.row(), before)

    async def test_database_failure_rolls_back_and_session_recovers(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        await self.connection.execute("ALTER TABLE content_vectors ADD CHECK (title <> '저장 실패')")
        with self.assertRaises(DBAPIError):
            await self.store.upsert(replace(self.content, space_id=999, title="저장 실패"), self.vector)
        self.assertEqual(await self.row(), before)
        await self.store.upsert(replace(self.content, title="복구 성공"), self.vector)
        self.assertEqual((await self.row())["title"], "복구 성공")

    async def test_invalid_vector_preserves_existing_row(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        with self.assertRaises(ValueError):
            await self.store.upsert(self.content, [1.0])
        self.assertEqual(await self.row(), before)

    async def test_database_failure_still_calls_success_notification(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        await self.connection.execute("ALTER TABLE content_vectors ADD CHECK (title <> '저장 실패')")
        provider, notify = AsyncMock(), AsyncMock()
        provider.embed_document.return_value = self.vector
        with self.assertLogs("app.services.analysis_completion", level="WARNING"):
            saved = await save_embedding_and_notify(
                build_content=lambda: replace(self.content, title="저장 실패"),
                embedding_service=EmbeddingService(provider, self.store, 768),
                notify=notify,
            )
        self.assertFalse(saved)
        notify.assert_awaited_once_with()
        self.assertEqual(await self.row(), before)

    async def test_locked_row_timeout_preserves_data_and_notifies(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        provider, notify = AsyncMock(), AsyncMock()
        provider.embed_document.return_value = self.vector
        async with self.connection.transaction():
            await self.connection.execute("SELECT 1 FROM content_vectors WHERE bookmark_id = 123 FOR UPDATE")
            with self.assertLogs("app.services.analysis_completion", level="WARNING"):
                saved = await save_embedding_and_notify(
                    build_content=lambda: replace(self.content, title="대기 중 변경"),
                    embedding_service=EmbeddingService(provider, self.store, 768),
                    notify=notify,
                    timeout_seconds=0.2,
                )
            self.assertFalse(saved)
            notify.assert_awaited_once_with()
            self.assertEqual(await self.row(), before)
        await self.store.upsert(replace(self.content, title="잠금 해제 후 저장"), self.vector)
        self.assertEqual((await self.row())["title"], "잠금 해제 후 저장")

    async def test_superseded_result_cannot_overwrite_latest_vector(self):
        newer = replace(self.content, analysis_request_id=uuid4(), title="최신 결과")
        await self.store.register_analysis(123, newer.analysis_request_id)
        # 다른 저장소 인스턴스도 같은 DB의 최신 요청을 확인해야 합니다.
        worker = ContentVectorRepository(async_sessionmaker(self.engine), 768)
        await worker.upsert(newer, self.vector)
        before = await self.row()
        with self.assertRaises(SupersededAnalysisError):
            await self.store.upsert(self.content, [0.0, 1.0] + [0.0] * 766)
        self.assertEqual(await self.row(), before)

    async def test_newer_request_failure_does_not_allow_an_older_result_to_write(self):
        await self.store.upsert(self.content, self.vector)
        before = await self.row()
        await self.store.register_analysis(123, uuid4())
        # 최신 분석이 저장에 실패해도 이전 분석으로 돌아가지 않습니다.
        with self.assertRaises(SupersededAnalysisError):
            await self.store.upsert(replace(self.content, title="늦은 이전 결과"), self.vector)
        self.assertEqual(await self.row(), before)

    async def test_unregistered_result_cannot_create_a_vector(self):
        with self.assertRaises(SupersededAnalysisError):
            await self.store.upsert(replace(self.content, bookmark_id=456), self.vector)
        self.assertEqual(await self.connection.fetchval(
            "SELECT count(*) FROM content_vectors WHERE bookmark_id=456"), 0)

    async def test_request_registration_uses_same_transaction_lock_as_storage(self):
        newer_id = uuid4()
        async with self.connection.transaction():
            await self.connection.execute(
                "SELECT analysis_request_id FROM bookmark_analysis_requests WHERE bookmark_id=123 FOR UPDATE")
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.store.register_analysis(123, newer_id), timeout=0.1)
        await self.store.register_analysis(123, newer_id)
        with self.assertRaises(SupersededAnalysisError):
            await self.store.upsert(self.content, self.vector)


class MigratedVectorStorageTests(VectorStorageTests):
    schema_files = ("content_vectors_before_metadata.sql", "add_vector_metadata.sql")

    async def test_legacy_row_remains_without_invented_metadata(self):
        row = await self.connection.fetchrow("SELECT * FROM content_vectors WHERE bookmark_id = 999")
        self.assertEqual(row["space_id"], 7)
        self.assertIsNone(row["title"])
        self.assertIsNone(row["summary"])
        self.assertIsNone(row["saved_at"])
        await self.store.register_analysis(999, self.content.analysis_request_id)
        await self.store.upsert(replace(self.content, bookmark_id=999), self.vector)
        saved_at = await self.connection.fetchval("SELECT saved_at FROM content_vectors WHERE bookmark_id = 999")
        self.assertEqual(saved_at, self.content.saved_at)
