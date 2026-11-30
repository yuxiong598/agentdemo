import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from pythonproject9.config import (
    AlertSettings,
    CPU_SAMPLE_INTERVAL_SECONDS,
    DiagnosisSettings,
    KnowledgeSettings,
    LLMSettings,
)
from pythonproject9.monitoring.alert_store import AlertStore
from pythonproject9.knowledge.service import KnowledgeService
from pythonproject9.monitoring.alerts import AlertMonitor
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.router.chat import router as chat_router
from pythonproject9.router.diagnosis import router as diagnosis_router
from pythonproject9.router.monitoring import router as monitoring_router
from pythonproject9.service.diagnosis import DiagnosisService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = LLMSettings()
    alert_settings = AlertSettings()
    alert_store = AlertStore(alert_settings.db_path)
    await asyncio.to_thread(alert_store.initialize)
    app.state.alert_store = alert_store
    diagnosis_settings = DiagnosisSettings()
    knowledge_settings = KnowledgeSettings()
    app.state.llm_settings = settings
    app.state.chat_lock = asyncio.Lock()

    async with httpx.AsyncClient(
        timeout=settings.timeout_seconds,
    ) as client:
        app.state.llm_client = client

        sampler = CpuSampler(
            interval_seconds=CPU_SAMPLE_INTERVAL_SECONDS,
        )
        app.state.cpu_sampler = sampler
        knowledge = (
            KnowledgeService(knowledge_settings, alert_settings.db_path.with_name("knowledge.sqlite3"))
            if knowledge_settings.enabled else None
        )
        diagnosis = DiagnosisService(
            client, settings, diagnosis_settings, alert_store.diagnoses, sampler, knowledge=knowledge,
        )
        app.state.diagnosis = diagnosis

        cpu_task = asyncio.create_task(
            sampler.run(),
            name="cpu-sampler",
        )
        app.state.cpu_sampler_task = cpu_task
        tasks = [cpu_task]
        app.state.alert_task = None
        app.state.alert_monitor = None
        if alert_settings.enabled:
            monitor = AlertMonitor(
                alert_settings,
                store=alert_store,
                client=client,
                llm_settings=settings,
                model_lock=app.state.chat_lock,
                cpu_sampler=sampler,
                diagnosis=diagnosis,
            )
            app.state.alert_monitor = monitor
            alert_task = asyncio.create_task(monitor.run(), name="monitoring-alerts")
            app.state.alert_task = alert_task
            tasks.append(alert_task)

        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await diagnosis.shutdown()
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception):
                    raise result


app = FastAPI(
    title="轻量级自用运维与故障诊断agent",
    lifespan=lifespan,
)

app.include_router(monitoring_router, prefix="/api")
app.include_router(chat_router, prefix="/api")
app.include_router(diagnosis_router, prefix="/api")

console_dir = Path(__file__).with_name("console_dist")
if (console_dir / "index.html").is_file():
    app.mount("/console", StaticFiles(directory=console_dir, html=True), name="console")
else:
    @app.get("/console/", include_in_schema=False)
    def unbuilt_console() -> PlainTextResponse:
        return PlainTextResponse(
            "控制台尚未构建。请在 frontend 目录运行 npm ci 和 npm run build，再重启 Agent。",
            status_code=503,
        )

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8000,
    )
