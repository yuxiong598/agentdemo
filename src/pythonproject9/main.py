import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from pythonproject9.config import (
    AlertSettings,
    CPU_SAMPLE_INTERVAL_SECONDS,
    LLMSettings,
)
from pythonproject9.monitoring.alert_store import AlertStore
from pythonproject9.monitoring.alerts import AlertMonitor
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.router.chat import router as chat_router
from pythonproject9.router.diagnosis import router as diagnosis_router
from pythonproject9.router.monitoring import router as monitoring_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = LLMSettings()
    alert_settings = AlertSettings()
    alert_store = None
    if alert_settings.enabled:
        alert_store = AlertStore(alert_settings.db_path)
        await asyncio.to_thread(alert_store.initialize)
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

        cpu_task = asyncio.create_task(
            sampler.run(),
            name="cpu-sampler",
        )
        app.state.cpu_sampler_task = cpu_task
        tasks = [cpu_task]
        app.state.alert_task = None
        if alert_store is not None:
            monitor = AlertMonitor(
                alert_settings,
                store=alert_store,
                client=client,
                llm_settings=settings,
                model_lock=app.state.chat_lock,
                cpu_sampler=sampler,
            )
            alert_task = asyncio.create_task(monitor.run(), name="monitoring-alerts")
            app.state.alert_task = alert_task
            tasks.append(alert_task)

        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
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

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8000,
    )
