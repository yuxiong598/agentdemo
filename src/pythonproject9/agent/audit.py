import asyncio
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pythonproject9.schemas.diagnosis import DiagnosisEvidence, DiagnosisReport
from pythonproject9.schemas.knowledge import KnowledgeCitation
from pythonproject9.schemas.llm import TokenUsage
from pythonproject9.service.diagnosis_store import DiagnosisStore


@dataclass
class DiagnosisAudit:
    store: DiagnosisStore
    task_id: UUID
    evidence: list[DiagnosisEvidence] = field(default_factory=list)
    sources: list[KnowledgeCitation] = field(default_factory=list)
    usage: TokenUsage | None = None
    report: DiagnosisReport | None = None
    tool_attempts: int = 0

    async def record(self, kind: str, details: dict[str, Any]) -> None:
        await asyncio.to_thread(self.store.record, self.task_id, kind, details)
