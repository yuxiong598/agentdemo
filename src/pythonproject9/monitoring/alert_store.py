import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal


type AlertTransition = Literal["triggered", "recovered"]


@dataclass(frozen=True)
class PendingAlertEmail:
    alert_id: int
    rule_key: str
    transition: AlertTransition
    rule_summary: str
    metrics_json: str
    diagnosis: str | None


class AlertStore:
    def __init__(self, path: Path) -> None:
        self._path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def initialize(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS alert_events (
                    id INTEGER PRIMARY KEY,
                    rule_key TEXT NOT NULL,
                    triggered_at TEXT NOT NULL,
                    trigger_metrics TEXT NOT NULL,
                    diagnosis_started INTEGER NOT NULL DEFAULT 0,
                    diagnosis TEXT,
                    recovered_at TEXT,
                    recovery_metrics TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS alert_one_active_per_rule
                    ON alert_events(rule_key) WHERE recovered_at IS NULL;
                CREATE TABLE IF NOT EXISTS alert_emails (
                    alert_id INTEGER NOT NULL REFERENCES alert_events(id),
                    transition TEXT NOT NULL CHECK (transition IN ('triggered', 'recovered')),
                    rule_summary TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'unconfirmed', 'sent', 'failed')),
                    attempted_at TEXT,
                    finished_at TEXT,
                    PRIMARY KEY (alert_id, transition)
                );
                CREATE INDEX IF NOT EXISTS alert_pending_emails
                    ON alert_emails(alert_id, transition) WHERE status = 'pending';
            """)

    def active_alert_id(self, rule_key: str) -> int | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM alert_events WHERE rule_key = ? AND recovered_at IS NULL",
                (rule_key,),
            ).fetchone()
            return row["id"] if row is not None else None

    def open_alert(
        self, rule_key: str, collected_at: datetime, metrics_json: str, rule_summary: str
    ) -> None:
        with self._connect() as db:
            inserted = db.execute("""
                INSERT INTO alert_events (rule_key, triggered_at, trigger_metrics)
                VALUES (?, ?, ?)
                ON CONFLICT (rule_key) WHERE recovered_at IS NULL DO NOTHING
                """, (rule_key, collected_at.isoformat(), metrics_json))
            if inserted.rowcount:
                db.execute("""
                    INSERT INTO alert_emails (alert_id, transition, rule_summary)
                    VALUES (?, 'triggered', ?)
                    """, (inserted.lastrowid, rule_summary))

    def recover_alert(
        self, alert_id: int, collected_at: datetime, metrics_json: str, rule_summary: str
    ) -> None:
        with self._connect() as db:
            updated = db.execute("""
                UPDATE alert_events SET recovered_at = ?, recovery_metrics = ?
                WHERE id = ? AND recovered_at IS NULL
                """, (collected_at.isoformat(), metrics_json, alert_id))
            if updated.rowcount:
                db.execute("""
                    INSERT INTO alert_emails (alert_id, transition, rule_summary)
                    VALUES (?, 'recovered', ?)
                    """, (alert_id, rule_summary))

    def pending_emails(self, rule_key: str | None = None) -> list[PendingAlertEmail]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT alert_id, rule_key, transition, rule_summary, diagnosis,
                    CASE transition WHEN 'triggered' THEN trigger_metrics
                        ELSE recovery_metrics END AS metrics_json
                FROM alert_emails JOIN alert_events ON alert_events.id = alert_id
                WHERE status = 'pending' AND (? IS NULL OR rule_key = ?)
                ORDER BY alert_id, transition = 'recovered'
                """, (rule_key, rule_key)).fetchall()
        return [PendingAlertEmail(**dict(row)) for row in rows]

    def claim_diagnosis(self, alert_id: int) -> bool:
        with self._connect() as db:
            return bool(db.execute("""
                UPDATE alert_events SET diagnosis_started = 1
                WHERE id = ? AND diagnosis_started = 0
                """, (alert_id,)).rowcount)

    def save_diagnosis(self, alert_id: int, diagnosis: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE alert_events SET diagnosis = ? WHERE id = ?", (diagnosis, alert_id))

    def claim_email(self, alert_id: int, transition: AlertTransition) -> bool:
        # Persist the attempt before SMTP so an interrupted send is not replayed.
        with self._connect() as db:
            return bool(db.execute("""
                UPDATE alert_emails SET status = 'unconfirmed', attempted_at = ?
                WHERE alert_id = ? AND transition = ? AND status = 'pending'
                """, (datetime.now(timezone.utc).isoformat(), alert_id, transition)).rowcount)

    def finish_email(self, alert_id: int, transition: AlertTransition, sent: bool) -> None:
        status = "sent" if sent else "failed"
        with self._connect() as db:
            db.execute("""
                UPDATE alert_emails SET status = ?, finished_at = ?
                WHERE alert_id = ? AND transition = ? AND status = 'unconfirmed'
                """, (status, datetime.now(timezone.utc).isoformat(), alert_id, transition))
