import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from pythonproject9.schemas.diagnosis import (
    DiagnosisEvent,
    DiagnosisOutcome,
    DiagnosisSource,
    DiagnosisStatus,
    DiagnosisTaskDetail,
)
from pythonproject9.storage import sqlite_connection


@dataclass(frozen=True)
class DiagnosisEventBatch:
    status: DiagnosisStatus
    events: list[DiagnosisEvent]


def _read_event(row: sqlite3.Row) -> DiagnosisEvent:
    return DiagnosisEvent.model_validate(dict(row) | {"details": json.loads(row["details"])})


class DiagnosisStore:
    def __init__(self, path: Path) -> None:
        self._path = path

    def initialize(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self._path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS diagnosis_tasks (
                    task_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL CHECK (source IN ('manual', 'alert')),
                    alert_id INTEGER,
                    status TEXT NOT NULL CHECK (status IN (
                        'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted'
                    )),
                    started_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    finished_at TEXT,
                    elapsed_ms INTEGER,
                    token_budget INTEGER NOT NULL,
                    usage TEXT,
                    answer TEXT,
                    report TEXT,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS diagnosis_events (
                    sequence INTEGER PRIMARY KEY,
                    task_id TEXT NOT NULL REFERENCES diagnosis_tasks(task_id),
                    kind TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS diagnosis_events_by_task
                    ON diagnosis_events(task_id, sequence);
                CREATE INDEX IF NOT EXISTS diagnosis_tasks_by_alert
                    ON diagnosis_tasks(alert_id) WHERE alert_id IS NOT NULL;
            """)

    def start(
        self, task_id: UUID, source: DiagnosisSource, alert_id: int | None,
        token_budget: int, timeout_seconds: float,
    ) -> None:
        now = datetime.now(UTC)
        timestamp = now.isoformat()
        expires_at = now + timedelta(seconds=timeout_seconds + 30)
        with sqlite_connection(self._path) as db:
            db.execute("""
                INSERT INTO diagnosis_tasks
                    (task_id, source, alert_id, status, started_at, expires_at, token_budget)
                VALUES (?, ?, ?, 'running', ?, ?, ?)
            """, (str(task_id), source, alert_id, timestamp, expires_at.isoformat(), token_budget))
            db.execute("""
                INSERT INTO diagnosis_events (task_id, kind, occurred_at, details)
                VALUES (?, 'task_started', ?, ?)
            """, (str(task_id), timestamp, json.dumps({"source": source, "alert_id": alert_id})))

    def record(self, task_id: UUID, kind: str, details: dict[str, Any]) -> None:
        with sqlite_connection(self._path) as db:
            db.execute("""
                INSERT INTO diagnosis_events (task_id, kind, occurred_at, details)
                SELECT task_id, ?, ?, ? FROM diagnosis_tasks
                WHERE task_id = ? AND status = 'running'
            """, (kind, datetime.now(UTC).isoformat(), json.dumps(details, ensure_ascii=False), str(task_id)))

    def finish(
        self, task_id: UUID, status: DiagnosisOutcome, elapsed_ms: int, *,
        answer: str | None = None, report: str | None = None,
        usage: str | None = None, error: str | None = None,
    ) -> None:
        timestamp = datetime.now(UTC).isoformat()
        with sqlite_connection(self._path) as db:
            updated = db.execute("""
                UPDATE diagnosis_tasks
                SET status = ?, finished_at = ?, elapsed_ms = ?, usage = ?, answer = ?, report = ?, error = ?
                WHERE task_id = ? AND status = 'running'
            """, (status, timestamp, elapsed_ms, usage, answer, report, error, str(task_id)))
            if updated.rowcount:
                db.execute("""
                    INSERT INTO diagnosis_events (task_id, kind, occurred_at, details)
                    VALUES (?, 'task_finished', ?, ?)
                """, (str(task_id), timestamp, json.dumps(
                    {"status": status, "elapsed_ms": elapsed_ms, "error": error}, ensure_ascii=False,
                )))

    def get(self, task_id: UUID) -> DiagnosisTaskDetail | None:
        with sqlite_connection(self._path) as db:
            db.execute("BEGIN")
            task = db.execute("SELECT * FROM diagnosis_tasks WHERE task_id = ?", (str(task_id),)).fetchone()
            if task is None:
                return None
            events = db.execute("""
                SELECT sequence, kind, occurred_at, details FROM diagnosis_events
                WHERE task_id = ? ORDER BY sequence
            """, (str(task_id),)).fetchall()

        if self._interrupt_expired(task_id, task):
            return self.get(task_id)

        data = dict(task)
        for field in ("usage", "report"):
            if data[field] is not None:
                data[field] = json.loads(data[field])
        data["events"] = [_read_event(event) for event in events]
        return DiagnosisTaskDetail.model_validate(data)

    def events_after(self, task_id: UUID, sequence: int) -> DiagnosisEventBatch | None:
        with sqlite_connection(self._path) as db:
            db.execute("BEGIN")
            task = db.execute("""
                SELECT status, started_at, expires_at FROM diagnosis_tasks WHERE task_id = ?
            """, (str(task_id),)).fetchone()
            if task is None:
                return None
            events = db.execute("""
                SELECT sequence, kind, occurred_at, details FROM diagnosis_events
                WHERE task_id = ? AND sequence > ? ORDER BY sequence
            """, (str(task_id), sequence)).fetchall()
        if self._interrupt_expired(task_id, task):
            return self.events_after(task_id, sequence)
        return DiagnosisEventBatch(task["status"], [_read_event(event) for event in events])

    def _interrupt_expired(self, task_id: UUID, task: sqlite3.Row) -> bool:
        now = datetime.now(UTC)
        if task["status"] != "running" or now < datetime.fromisoformat(task["expires_at"]):
            return False
        elapsed_ms = round((now - datetime.fromisoformat(task["started_at"])).total_seconds() * 1000)
        self.finish(task_id, "interrupted", elapsed_ms, error="任务中断，未记录结束结果。")
        return True

    def for_alert(self, alert_id: int) -> UUID | None:
        with sqlite_connection(self._path) as db:
            task = db.execute(
                "SELECT task_id FROM diagnosis_tasks WHERE alert_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (alert_id,),
            ).fetchone()
        return UUID(task["task_id"]) if task is not None else None
