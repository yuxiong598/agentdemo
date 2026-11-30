from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


type AlertStatus = Literal["active", "recovered"]
type AlertHistoryFilter = Literal["all", "active", "recovered"]


class AlertHistoryItem(BaseModel):
    alert_id: int
    kind: str
    target: str | None
    status: AlertStatus
    summary: str | None
    trigger_result: str | None
    triggered_at: datetime
    recovered_at: datetime | None
    task_id: UUID | None


class AlertHistoryPage(BaseModel):
    items: list[AlertHistoryItem]
    next_before_id: int | None
