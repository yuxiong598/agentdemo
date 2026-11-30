from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from pythonproject9.schemas.knowledge import KnowledgeCitation
from pythonproject9.schemas.llm import TokenUsage


type DiagnosisSource = Literal["manual", "alert"]
type DiagnosisOutcome = Literal["succeeded", "failed", "timed_out", "cancelled", "interrupted"]
type DiagnosisStatus = Literal["running"] | DiagnosisOutcome


class DiagnosisEvidence(BaseModel):
    evidence_id: str
    tool: str
    collected_at: datetime


class DiagnosisCause(BaseModel):
    description: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)


class DiagnosisFindings(BaseModel):
    observations: list[str]
    possible_causes: list[DiagnosisCause]
    verification_steps: list[str]


class DiagnosisReport(DiagnosisFindings):
    evidence: list[DiagnosisEvidence]
    sources: list[KnowledgeCitation] = Field(default_factory=list)


class DiagnosisEvent(BaseModel):
    sequence: int
    kind: str
    occurred_at: datetime
    details: dict[str, Any]


class DiagnosisTaskAccepted(BaseModel):
    task_id: UUID


class DiagnosisTaskDetail(BaseModel):
    task_id: UUID
    source: DiagnosisSource
    alert_id: int | None
    status: DiagnosisStatus
    started_at: datetime
    finished_at: datetime | None
    elapsed_ms: int | None
    token_budget: int
    usage: TokenUsage | None
    answer: str | None
    report: DiagnosisReport | None
    error: str | None
    events: list[DiagnosisEvent]
