import sqlite3
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request

from pythonproject9.config import DISK_PATH
from pythonproject9.monitoring.alert_store import AlertStore
from pythonproject9.monitoring.alerts import AlertMonitor
from pythonproject9.monitoring.collector import collect_memory,collect_disk,collect_top_memory_processes
from pythonproject9.schemas.alerts import AlertHistoryFilter, AlertHistoryPage
from pythonproject9.schemas.monitoring import MemorySnapshot, DiskSnapshot,ProcessMemorySnapshot
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.monitoring import CpuSnapshot, HealthTargetStatus

router = APIRouter(prefix="/monitoring",tags=["服务器监控"])


@router.get("/health", response_model=list[HealthTargetStatus])
async def read_health(request: Request) -> list[HealthTargetStatus]:
    monitor: AlertMonitor | None = request.app.state.alert_monitor
    snapshots = monitor.latest_health if monitor is not None else {}
    targets = []
    for target in sorted(request.app.state.diagnosis.settings.health_urls):
        snapshot = snapshots.get(target)
        if monitor is None:
            status = "paused"
        elif request.app.state.alert_task.done():
            status = "unavailable"
        elif snapshot is None:
            status = "pending"
        elif snapshot.healthy:
            status = "healthy"
        elif snapshot.failed:
            status = "failed"
        else:
            status = "unexpected"
        targets.append(HealthTargetStatus(target=target, status=status, last_check=snapshot))
    return targets


@router.get("/alerts", response_model=AlertHistoryPage)
def read_alerts(
    request: Request,
    status: AlertHistoryFilter = "all",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
) -> AlertHistoryPage:
    store: AlertStore = request.app.state.alert_store
    try:
        return store.history(status, limit, before_id)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="告警记录暂时无法读取。") from exc

@router.get("/memory",response_model=MemorySnapshot)
def read_memory()->MemorySnapshot:
    return collect_memory()

@router.get("/disk",response_model = DiskSnapshot)
def read_disk()->DiskSnapshot:
    try:
        return collect_disk(DISK_PATH)
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail="暂时无法读取配置的磁盘信息。",
        ) from exc

@router.get("/cpu", response_model=CpuSnapshot)
async def read_cpu(request: Request) -> CpuSnapshot:
    sampler: CpuSampler = request.app.state.cpu_sampler
    task = request.app.state.cpu_sampler_task

    if task.done():
        raise HTTPException(
            status_code=503,
            detail="CPU 采样任务已停止。",
        )

    snapshot = sampler.latest
    if snapshot is None:
        raise HTTPException(
            status_code=503,
            detail="CPU 正在准备首次采样，请稍后重试。",
        )

    return snapshot

@router.get("/processes", response_model=ProcessMemorySnapshot)
def read_processes(
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ProcessMemorySnapshot:
    return collect_top_memory_processes(limit=limit)
