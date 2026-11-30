import asyncio
import logging
import sqlite3
from pathlib import Path
from threading import Lock

from pythonproject9.config import KnowledgeSettings
from pythonproject9.knowledge.index import KnowledgeIndex
from pythonproject9.knowledge.vectors import LocalVectors
from pythonproject9.schemas.knowledge import KnowledgeExcerpt


logger = logging.getLogger(__name__)


class KnowledgeService:
    def __init__(self, settings: KnowledgeSettings, path: Path) -> None:
        self._settings = settings
        self._index = KnowledgeIndex(path)
        self._vectors = LocalVectors(
            self._index, settings.bge_cache_dir or path.with_name("bge-cache"), path.with_name("knowledge-chroma"),
        ) if settings.semantic_enabled else None
        self._ready = False
        self._lock = Lock()

    async def retrieve(self, question: str) -> list[KnowledgeExcerpt]:
        return await asyncio.to_thread(self._retrieve, question)

    def _retrieve(self, question: str) -> list[KnowledgeExcerpt]:
        with self._lock:
            try:
                if not self._ready:
                    self._index.initialize()
                    self._ready = True
                self._index.sync(self._settings.directory)
                limit = self._settings.max_results
                candidates = limit * 4
                lexical = self._index.lexical(question, candidates)
                semantic = self._semantic(question, candidates)
                scores: dict[int, float] = {}
                for ranking in (lexical, semantic):
                    for rank, row_id in enumerate(ranking, start=1):
                        scores[row_id] = scores.get(row_id, 0) + 1 / (60 + rank)
                ranked = sorted(scores, key=lambda row_id: scores[row_id], reverse=True)[:limit]
                return self._index.excerpts(ranked)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Knowledge index unavailable (%s)", type(exc).__name__)
                return []

    def _semantic(self, question: str, limit: int) -> list[int]:
        if self._vectors is None:
            return []
        try:
            return self._vectors.search(question, limit)
        except Exception as exc:
            # Keep FTS available if optional model files or the Chroma index are unreadable.
            logger.warning("Knowledge embeddings unavailable (%s)", type(exc).__name__)
            return []
