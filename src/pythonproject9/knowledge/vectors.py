from __future__ import annotations

from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING

from pythonproject9.knowledge.index import KnowledgeIndex

if TYPE_CHECKING:
    from chromadb.api.models.Collection import Collection
    from fastembed import TextEmbedding


BGE_MODEL = "BAAI/bge-small-zh-v1.5"
_COLLECTION = "runbooks-bge-small-zh-v1-5"
_INDEX_BATCH = 16


def load_bge(cache_dir: Path, *, local_files_only: bool = True) -> TextEmbedding:
    from fastembed import TextEmbedding

    return TextEmbedding(
        model_name=BGE_MODEL, cache_dir=str(cache_dir), threads=1, local_files_only=local_files_only,
    )


class LocalVectors:
    def __init__(self, index: KnowledgeIndex, cache_dir: Path, chroma_dir: Path) -> None:
        self._index = index
        self._cache_dir = cache_dir
        self._chroma_dir = chroma_dir
        self._embedder: TextEmbedding | None = None
        self._collection: Collection | None = None

    def _get_collection(self) -> Collection:
        if self._collection is None:
            import chromadb
            from chromadb.config import Settings

            client = chromadb.PersistentClient(
                path=str(self._chroma_dir),
                settings=Settings(anonymized_telemetry=False, chroma_otel_granularity="none"),
            )
            self._collection = client.get_or_create_collection(
                _COLLECTION, embedding_function=None, configuration={"hnsw": {"space": "cosine"}},
            )
        return self._collection

    def search(self, question: str, limit: int) -> list[int]:
        if not self._cache_dir.is_dir():
            return []
        keys = self._index.vector_keys()
        if not keys and self._collection is None and not self._chroma_dir.is_dir():
            return []
        collection = self._get_collection()
        known = set(collection.get(include=[])["ids"])
        stale = known - keys.keys()
        for ids in batched(sorted(stale), 256):
            collection.delete(ids=list(ids))
        if not keys:
            return []
        if self._embedder is None:
            self._embedder = load_bge(self._cache_dir)

        pending = [key for key in keys if key not in known][:_INDEX_BATCH]
        if pending:
            texts = self._index.embedding_texts([keys[key] for key in pending])
            ids = [key for key in pending if keys[key] in texts]
            if ids:
                vectors = [
                    vector.tolist()
                    for vector in self._embedder.passage_embed([texts[keys[key]] for key in ids], batch_size=2)
                ]
                collection.upsert(ids=ids, embeddings=vectors)

        count = collection.count()
        if not count:
            return []
        query = next(iter(self._embedder.query_embed(question))).tolist()
        results = collection.query(query_embeddings=[query], n_results=min(limit, count), include=["distances"])
        return [
            keys[key] for key, distance in zip(results["ids"][0], results["distances"][0], strict=True)
            if key in keys and distance <= 0.65
        ]
