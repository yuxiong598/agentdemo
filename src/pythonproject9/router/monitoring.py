from http.client import responses

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Request
from fastapi import Query
from httpx import HTTPError
from typing import Annotated

from pythonproject9.config import DISK_PATH
from pythonproject9.monitoring.collector import collect_memory,collect_disk,collect_top_memory_processes
from pythonproject9.schemas.monitoring import MemorySnapshot, DiskSnapshot,ProcessMemorySnapshot
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.monitoring import CpuSnapshot

router = APIRouter(prefix="/monitoring",tags=["服务器监控"])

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