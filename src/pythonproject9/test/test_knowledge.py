import asyncio
import sqlite3
from array import array
from contextlib import closing

import pytest

from pythonproject9.config import KnowledgeSettings
from pythonproject9.knowledge import vectors
from pythonproject9.knowledge.service import KnowledgeService


def test_markdown_changes_and_deletions_replace_only_affected_index_rows(tmp_path):
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    edited = runbooks / "web.md"
    edited.write_text("# 网站\n\n## 网关故障\n\n故障代码 ZEBRA7788，排查反向代理。", encoding="utf-8")
    (runbooks / "cpu.md").write_text("# CPU\n\n另一个事件代号 RAVEN2200。", encoding="utf-8")
    db_path = tmp_path / "knowledge.sqlite3"

    async def run():
        settings = KnowledgeSettings(_env_file=None, directory=runbooks, semantic_enabled=False)
        service = KnowledgeService(settings, db_path)
        first = await service.retrieve("怎么排查反向代理")
        assert first[0].path == "web.md"
        assert first[0].section == "网站 / 网关故障"
        with closing(sqlite3.connect(db_path)) as db:
            unchanged_id = db.execute("SELECT id FROM passages WHERE path = 'cpu.md'").fetchone()[0]

        edited.write_text("# 网站\n\n## 网关故障\n\n新的故障代码 HORNET8350。", encoding="utf-8")
        assert await service.retrieve("ZEBRA7788") == []
        assert (await service.retrieve("HORNET8350"))[0].path == "web.md"
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute("SELECT id FROM passages WHERE path = 'cpu.md'").fetchone()[0] == unchanged_id

        edited.unlink()
        assert await service.retrieve("HORNET8350") == []
        assert (await service.retrieve("RAVEN2200"))[0].path == "cpu.md"

    asyncio.run(run())


def test_chroma_recall_reuses_vectors_and_removes_deleted_runbooks(tmp_path, monkeypatch):
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    edited = runbooks / "a.md"
    edited.write_text("# 上游代理\n\n检查反向代理连接。", encoding="utf-8")
    (runbooks / "b.md").write_text("# 磁盘容量\n\n清点已有日志占用。", encoding="utf-8")
    cache = tmp_path / "bge-cache"
    cache.mkdir()
    indexed = []

    class FakeBge:
        def passage_embed(self, texts, *, batch_size):
            indexed.extend(texts)
            for text in texts:
                yield array("f", [0, 1] if "磁盘" in text else [1, 0])

        def query_embed(self, question):
            yield array("f", [1, 0])

    def load(path, *, local_files_only=True):
        assert path == cache and local_files_only is True
        return FakeBge()

    monkeypatch.setattr(vectors, "load_bge", load)
    settings = KnowledgeSettings(_env_file=None, directory=runbooks, bge_cache_dir=cache)
    db_path = tmp_path / "knowledge.sqlite3"

    async def run():
        service = KnowledgeService(settings, db_path)
        hits = await service.retrieve("upstream unreachable")
        assert [hit.path for hit in hits] == ["a.md"]
        assert len(indexed) == 2

        # The new service instance reads the vectors stored on disk.
        reopened = KnowledgeService(settings, db_path)
        assert (await reopened.retrieve("origin unavailable"))[0].path == "a.md"
        assert len(indexed) == 2
        edited.write_text("# 网关说明\n\n检查反向代理日志。", encoding="utf-8")
        assert (await reopened.retrieve("upstream unavailable"))[0].section == "网关说明"
        assert len(indexed) == 3
        edited.unlink()
        assert await reopened.retrieve("upstream unavailable") == []
        assert reopened._vectors._get_collection().count() == 1

    asyncio.run(run())


def test_unavailable_bge_weights_fall_back_to_fts(tmp_path, monkeypatch):
    cache = tmp_path / "bge-cache"
    cache.mkdir()

    def unavailable(path, *, local_files_only=True):
        assert path == cache and local_files_only is True
        raise OSError("model files not cached")

    monkeypatch.setattr(vectors, "load_bge", unavailable)
    settings = KnowledgeSettings(_env_file=None, bge_cache_dir=cache)
    service = KnowledgeService(settings, tmp_path / "knowledge.sqlite3")
    assert asyncio.run(service.retrieve("HTTP 503"))[0].path == "docker-http-503.md"


def test_common_chinese_request_words_do_not_outweigh_the_metric(tmp_path):
    async def run():
        settings = KnowledgeSettings(_env_file=None, semantic_enabled=False)
        service = KnowledgeService(settings, tmp_path / "knowledge.sqlite3")
        hits = await service.retrieve("检查当前内存")
        assert hits and ("内存" in hits[0].section or "内存" in hits[0].text)

    asyncio.run(run())
