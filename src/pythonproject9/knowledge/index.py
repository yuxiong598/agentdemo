from hashlib import sha256
from pathlib import Path

from pythonproject9.knowledge.markdown import CHUNK_CHARS, keyword_query, markdown_chunks, search_terms
from pythonproject9.schemas.knowledge import KnowledgeExcerpt
from pythonproject9.storage import sqlite_connection


_FILE_LIMIT = 256 * 1024
_INDEX_PROFILE = f"markdown-chunk-{CHUNK_CHARS}\n".encode()


class KnowledgeIndex:
    def __init__(self, path: Path) -> None:
        self._path = path

    def initialize(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self._path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents (path TEXT PRIMARY KEY, digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS passages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
                    section TEXT NOT NULL, body TEXT NOT NULL, terms TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS passages_by_path ON passages(path);
                CREATE VIRTUAL TABLE IF NOT EXISTS passage_search USING fts5(
                    terms, content='passages', content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS passages_insert AFTER INSERT ON passages BEGIN
                    INSERT INTO passage_search(rowid, terms) VALUES (new.id, new.terms);
                END;
                CREATE TRIGGER IF NOT EXISTS passages_delete AFTER DELETE ON passages BEGIN
                    INSERT INTO passage_search(passage_search, rowid, terms)
                    VALUES ('delete', old.id, old.terms);
                END;
            """)

    def sync(self, directory: Path) -> None:
        directory = directory.resolve(strict=True)
        if not directory.is_dir():
            raise NotADirectoryError(directory)
        with sqlite_connection(self._path) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = dict(db.execute("SELECT path, digest FROM documents").fetchall())
            seen = set()
            for path in sorted(directory.rglob("*")):
                if path.suffix.lower() != ".md" or path.is_symlink() or not path.is_file():
                    continue
                if not path.resolve().is_relative_to(directory):
                    continue
                with path.open("rb") as source:
                    data = source.read(_FILE_LIMIT + 1)
                if len(data) > _FILE_LIMIT:
                    continue
                try:
                    text = data.decode("utf-8-sig")
                except UnicodeDecodeError:
                    continue
                name = path.relative_to(directory).as_posix()
                seen.add(name)
                digest = sha256(_INDEX_PROFILE + data).hexdigest()
                if existing.get(name) == digest:
                    continue
                db.execute("DELETE FROM documents WHERE path = ?", (name,))
                db.execute("INSERT INTO documents(path, digest) VALUES (?, ?)", (name, digest))
                db.executemany(
                    "INSERT INTO passages(path, section, body, terms) VALUES (?, ?, ?, ?)",
                    ((name, section, body, " ".join(search_terms(f"{name}\n{section}\n{body}")))
                     for section, body in markdown_chunks(text)),
                )
            db.executemany("DELETE FROM documents WHERE path = ?", ((name,) for name in existing.keys() - seen))

    def lexical(self, query: str, limit: int) -> list[int]:
        match = keyword_query(query)
        if not match:
            return []
        with sqlite_connection(self._path) as db:
            rows = db.execute("""
                SELECT rowid FROM passage_search WHERE passage_search MATCH ?
                ORDER BY bm25(passage_search), rowid LIMIT ?
            """, (match, limit)).fetchall()
        return [row[0] for row in rows]

    def vector_keys(self) -> dict[str, int]:
        with sqlite_connection(self._path) as db:
            rows = db.execute("SELECT id, path, section, body FROM passages ORDER BY id")
            keys = {}
            for row in rows:
                row_id, path, section, body = row
                checksum = sha256(f"{path}\0{section}\0{body}".encode()).hexdigest()
                keys[f"{row_id}:{checksum}"] = row_id
        return keys

    def embedding_texts(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        placeholders = ", ".join("?" for _ in ids)
        with sqlite_connection(self._path) as db:
            rows = db.execute(f"SELECT id, section, body FROM passages WHERE id IN ({placeholders})", ids)
            # Bound the heading length so the 512-token model still sees the body.
            return {row["id"]: row["section"][:100] + "\n" + row["body"] for row in rows}

    def excerpts(self, ranked: list[int]) -> list[KnowledgeExcerpt]:
        if not ranked:
            return []
        placeholders = ", ".join("?" for _ in ranked)
        with sqlite_connection(self._path) as db:
            rows = db.execute(
                f"SELECT id, path, section, body FROM passages WHERE id IN ({placeholders})", ranked,
            ).fetchall()
        by_id = {row["id"]: row for row in rows}
        return [
            KnowledgeExcerpt(evidence_id=f"K{index}", path=row["path"], section=row["section"], text=row["body"])
            for index, row_id in enumerate(ranked, start=1) if (row := by_id.get(row_id)) is not None
        ]
