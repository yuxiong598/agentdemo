import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent

from pythonproject9.agent.loop import AgentError
from pythonproject9.config import LLMSettings
from pythonproject9.llm.client import LLMRequestError
from pythonproject9.schemas.chat import ChatReply, ChatRequest
from pythonproject9.schemas.diagnosis import DiagnosisTaskAccepted, DiagnosisTaskDetail
from pythonproject9.service.diagnosis import DiagnosisBusyError, DiagnosisService
from pythonproject9.service.diagnosis_store import DiagnosisEventBatch, DiagnosisStore


router = APIRouter(prefix="/diagnosis", tags=["故障诊断"])
TASK_ID_HEADER = "X-Diagnosis-Task-ID"
_MAX_SEQUENCE = 2**63 - 1
logger = logging.getLogger(__name__)


def _require_model(settings: LLMSettings) -> None:
    if not settings.api_key.get_secret_value().strip():
        raise HTTPException(status_code=503, detail="尚未配置模型 API Key。")


@router.post("", response_model=ChatReply)
async def diagnose(
    payload: ChatRequest,
    request: Request,
    response: Response,
) -> ChatReply:
    settings: LLMSettings = request.app.state.llm_settings
    diagnosis: DiagnosisService = request.app.state.diagnosis
    lock: asyncio.Lock = request.app.state.chat_lock

    _require_model(settings)

    if lock.locked():
        raise HTTPException(
            status_code=429,
            detail="已有模型任务正在执行，请稍后重试。",
        )

    async with lock:
        task_id = uuid4()
        headers = {TASK_ID_HEADER: str(task_id)}
        try:
            reply = await diagnosis.run(task_id, payload, source="manual")
        except AgentError as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers=headers,
            ) from exc
        except LLMRequestError as exc:
            raise HTTPException(
                status_code=502,
                detail=str(exc),
                headers=headers,
            ) from exc
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=503, detail="诊断记录暂时无法写入。", headers=headers,
            ) from exc
        except Exception as exc:
            logger.error("Diagnosis task %s failed (%s)", task_id, type(exc).__name__)
            raise HTTPException(
                status_code=500, detail="诊断任务内部错误。", headers=headers,
            ) from exc
        response.headers.update(headers)
        return reply


@router.post("/tasks", status_code=202, response_model=DiagnosisTaskAccepted)
async def submit(payload: ChatRequest, request: Request, response: Response) -> DiagnosisTaskAccepted:
    diagnosis: DiagnosisService = request.app.state.diagnosis
    _require_model(diagnosis.llm_settings)
    try:
        task_id = await diagnosis.submit(payload, request.app.state.chat_lock)
    except DiagnosisBusyError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="诊断记录暂时无法写入。") from exc
    response.headers[TASK_ID_HEADER] = str(task_id)
    response.headers["Location"] = request.url_for("get_task", task_id=task_id).path
    return DiagnosisTaskAccepted(task_id=task_id)


@router.get("/{task_id}", response_model=DiagnosisTaskDetail)
async def get_task(task_id: UUID, request: Request) -> DiagnosisTaskDetail:
    diagnosis: DiagnosisService = request.app.state.diagnosis
    try:
        task = await asyncio.to_thread(diagnosis.store.get, task_id)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="诊断记录暂时无法读取。") from exc
    if task is None:
        raise HTTPException(status_code=404, detail="诊断任务不存在。")
    return task


@dataclass(frozen=True)
class _DiagnosisStream:
    store: DiagnosisStore
    first_batch: DiagnosisEventBatch
    cursor: int


async def _open_stream(
    task_id: UUID, request: Request,
    after: Annotated[int, Query(ge=0, le=_MAX_SEQUENCE)] = 0,
    last_event_id: Annotated[int | None, Header(ge=0, le=_MAX_SEQUENCE)] = None,
) -> _DiagnosisStream:
    diagnosis: DiagnosisService = request.app.state.diagnosis
    cursor = max(after, last_event_id or 0)
    try:
        batch = await asyncio.to_thread(diagnosis.store.events_after, task_id, cursor)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="诊断记录暂时无法读取。") from exc
    if batch is None:
        raise HTTPException(status_code=404, detail="诊断任务不存在。")
    return _DiagnosisStream(diagnosis.store, batch, cursor)


@router.get("/{task_id}/events", response_class=EventSourceResponse)
async def stream_events(
    task_id: UUID, stream: Annotated[_DiagnosisStream, Depends(_open_stream)],
) -> AsyncIterator[ServerSentEvent]:
    cursor = stream.cursor
    batch = stream.first_batch
    while batch is not None:
        for event in batch.events:
            cursor = event.sequence
            yield ServerSentEvent(event="task_event", id=str(cursor), data=event)
        if batch.status != "running":
            yield ServerSentEvent(event="stream_end", data={"status": batch.status})
            return
        await asyncio.sleep(0.5)
        try:
            batch = await asyncio.to_thread(stream.store.events_after, task_id, cursor)
        except sqlite3.Error:
            yield ServerSentEvent(event="stream_error", data={"detail": "诊断记录暂时无法读取。"})
            return
