import asyncio
import logging
from contextlib import nullcontext
from time import perf_counter
from uuid import UUID, uuid4

import httpx

from pythonproject9.agent.audit import DiagnosisAudit
from pythonproject9.agent.loop import AgentError
from pythonproject9.agent.runner import AgentTimeoutError, run_graph_agent
from pythonproject9.config import DiagnosisSettings, LLMSettings
from pythonproject9.knowledge.service import KnowledgeService
from pythonproject9.llm.client import LLMRequestError, LLMTimeoutError
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.chat import ChatReply, ChatRequest
from pythonproject9.schemas.diagnosis import DiagnosisOutcome, DiagnosisSource
from pythonproject9.schemas.monitoring import HttpHealthSnapshot
from pythonproject9.service.diagnosis_store import DiagnosisStore


logger = logging.getLogger(__name__)


class DiagnosisBusyError(Exception):
    """共享模型锁当前由另一个任务持有。"""


class DiagnosisService:
    def __init__(
        self, client: httpx.AsyncClient, llm_settings: LLMSettings, settings: DiagnosisSettings,
        store: DiagnosisStore, cpu_sampler: CpuSampler,
        *, knowledge: KnowledgeService | None = None,
    ) -> None:
        self.client = client
        self.llm_settings = llm_settings
        self.settings = settings
        self.store = store
        self.cpu_sampler = cpu_sampler
        self._knowledge = knowledge
        self._submitted: asyncio.Task[None] | None = None

    async def submit(self, request: ChatRequest, lock: asyncio.Lock) -> UUID:
        if lock.locked():
            raise DiagnosisBusyError("已有模型任务正在执行，请稍后重试。")
        await lock.acquire()
        task_id = uuid4()
        ready: asyncio.Future[Exception | None] = asyncio.get_running_loop().create_future()

        def release(_: asyncio.Task[None]) -> None:
            lock.release()
            if not ready.done():
                ready.cancel()

        self._submitted = asyncio.create_task(
            self._run_submitted(task_id, request, ready), name=f"diagnosis-{task_id}",
        )
        self._submitted.add_done_callback(release)
        error = await asyncio.shield(ready)
        if error is not None:
            raise error
        return task_id

    async def _run_submitted(
        self, task_id: UUID, request: ChatRequest, ready: asyncio.Future[Exception | None],
    ) -> None:
        try:
            await self.run(task_id, request, source="manual", _ready=ready)
        except Exception as exc:
            if not ready.done():
                ready.set_result(exc)
            else:
                logger.warning("Background diagnosis %s ended with %s", task_id, type(exc).__name__)

    async def shutdown(self) -> None:
        if self._submitted is not None:
            self._submitted.cancel()
            await asyncio.gather(self._submitted, return_exceptions=True)

    async def run(
        self, task_id: UUID, request: ChatRequest, *,
        source: DiagnosisSource, alert_id: int | None = None,
        timeout_seconds: float = 120, lock: asyncio.Lock | None = None,
        health_alert: HttpHealthSnapshot | None = None,
        _ready: asyncio.Future[Exception | None] | None = None,
    ) -> ChatReply:
        audit = DiagnosisAudit(self.store, task_id)
        started = perf_counter()
        create = asyncio.create_task(asyncio.to_thread(
            self.store.start, task_id, source, alert_id, self.settings.token_budget, timeout_seconds,
        ))
        reply = None
        status: DiagnosisOutcome = "failed"
        error = "诊断任务内部错误。"
        try:
            await asyncio.shield(create)
            if _ready is not None:
                _ready.set_result(None)
            if not self.llm_settings.api_key.get_secret_value().strip():
                raise LLMRequestError("尚未配置模型 API Key。")
            async with asyncio.timeout(timeout_seconds):
                async with (lock if lock is not None else nullcontext()):
                    excerpts = await self._knowledge.retrieve(request.question) if self._knowledge is not None else None
                    reply = await run_graph_agent(
                        self.client, self.llm_settings, request,
                        max_model_calls=3 if source == "alert" else 10,
                        max_tool_calls=4 if source == "alert" else 8,
                        total_timeout_seconds=timeout_seconds, cpu_sampler=self.cpu_sampler,
                        diagnosis_settings=self.settings, audit=audit, health_alert=health_alert,
                        knowledge_excerpts=excerpts,
                    )
            status = "succeeded"
            error = None
            return reply
        except (TimeoutError, AgentTimeoutError) as exc:
            status = "timed_out"
            error = "Agent 任务总耗时超过限制。"
            raise AgentTimeoutError(error) from exc
        except asyncio.CancelledError:
            status = "cancelled"
            error = "诊断任务已取消。"
            raise
        except LLMTimeoutError as exc:
            status = "timed_out"
            error = str(exc)
            raise
        except (LLMRequestError, AgentError) as exc:
            error = str(exc)
            raise
        finally:
            # If cancellation arrived during the insert, wait for it before the
            # terminal update so the two writes cannot commit out of order.
            await create
            await asyncio.to_thread(
                self.store.finish, task_id, status, round((perf_counter() - started) * 1000),
                answer=reply.answer if reply is not None else None,
                report=audit.report.model_dump_json() if audit.report is not None else None,
                usage=audit.usage.model_dump_json() if audit.usage is not None else None, error=error,
            )
