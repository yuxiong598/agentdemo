from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from pythonproject9.schemas.alerts import AlertHistoryFilter, AlertHistoryItem, AlertHistoryPage
from pythonproject9.schemas.monitoring import HttpHealthSnapshot
from pythonproject9.service.diagnosis_store import DiagnosisStore
from pythonproject9.storage import sqlite_connection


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
        self.diagnoses = DiagnosisStore(path)

    def initialize(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self._path) as db:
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
        self.diagnoses.initialize()

    def active_alert_id(self, rule_key: str) -> int | None:
        with sqlite_connection(self._path) as db:
            row = db.execute(
                "SELECT id FROM alert_events WHERE rule_key = ? AND recovered_at IS NULL",
                (rule_key,),
            ).fetchone()
            return row["id"] if row is not None else None

    def history(
        self, status: AlertHistoryFilter, limit: int, before_id: int | None,
    ) -> AlertHistoryPage:
        with sqlite_connection(self._path) as db:
            rows = db.execute("""
                SELECT event.id AS alert_id, event.rule_key, event.triggered_at, event.recovered_at,
                    event.trigger_metrics, email.rule_summary AS summary,
                    (
                        SELECT task_id FROM diagnosis_tasks AS task
                        WHERE task.alert_id = event.id
                        ORDER BY task.started_at DESC, task.rowid DESC LIMIT 1
                    ) AS task_id
                FROM alert_events AS event
                LEFT JOIN alert_emails AS email
                    ON email.alert_id = event.id AND email.transition = 'triggered'
                WHERE (? IS NULL OR event.id < ?)
                    AND (
                        ? = 'all'
                        OR (? = 'active' AND event.recovered_at IS NULL)
                        OR (? = 'recovered' AND event.recovered_at IS NOT NULL)
                    )
                ORDER BY event.id DESC LIMIT ?
            """, (before_id, before_id, status, status, status, limit + 1)).fetchall()

        items = []
        for row in rows[:limit]:
            kind, _, target = row["rule_key"].partition(":")
            trigger_result = None
            if kind == "http_health":
                try:
                    snapshot = HttpHealthSnapshot.model_validate_json(row["trigger_metrics"])
                except ValidationError:
                    pass
                else:
                    trigger_result = snapshot.summary
            items.append(AlertHistoryItem(
                alert_id=row["alert_id"], kind=kind, target=target or None,
                status="active" if row["recovered_at"] is None else "recovered",
                summary=row["summary"], trigger_result=trigger_result,
                triggered_at=row["triggered_at"], recovered_at=row["recovered_at"],
                task_id=row["task_id"],
            ))
        return AlertHistoryPage(items=items, next_before_id=items[-1].alert_id if len(rows) > limit else None)

    def open_alert(
        self, rule_key: str, collected_at: datetime, metrics_json: str, rule_summary: str
    ) -> None:
        with sqlite_connection(self._path) as db:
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
        with sqlite_connection(self._path) as db:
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
        with sqlite_connection(self._path) as db:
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
        with sqlite_connection(self._path) as db:
            return bool(db.execute("""
                UPDATE alert_events SET diagnosis_started = 1
                WHERE id = ? AND diagnosis_started = 0
                """, (alert_id,)).rowcount)

    def save_diagnosis(self, alert_id: int, diagnosis: str) -> None:
        with sqlite_connection(self._path) as db:
            db.execute("UPDATE alert_events SET diagnosis = ? WHERE id = ?", (diagnosis, alert_id))

    def claim_email(self, alert_id: int, transition: AlertTransition) -> bool:
        # Persist the attempt before SMTP so an interrupted send is not replayed.
        with sqlite_connection(self._path) as db:
            return bool(db.execute("""
                UPDATE alert_emails SET status = 'unconfirmed', attempted_at = ?
                WHERE alert_id = ? AND transition = ? AND status = 'pending'
                """, (datetime.now(timezone.utc).isoformat(), alert_id, transition)).rowcount)

    def finish_email(self, alert_id: int, transition: AlertTransition, sent: bool) -> None:
        status = "sent" if sent else "failed"
        with sqlite_connection(self._path) as db:
            db.execute("""
                UPDATE alert_emails SET status = ?, finished_at = ?
                WHERE alert_id = ? AND transition = ? AND status = 'unconfirmed'
                """, (status, datetime.now(timezone.utc).isoformat(), alert_id, transition))
