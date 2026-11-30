from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from pythonproject9.schemas.tools import ToolTarget

class MemorySnapshot(BaseModel):
    collected_at: datetime
    total_bytes: int = Field(gt=0,description="总物理内存，单位为字节")
    available_bytes: int = Field(ge=0,description="可用物理内存，单位为字节")
    used_percentage: float = Field(ge=0,le=100,description="内存使用率")

class DiskSnapshot(BaseModel):
    collected_at: datetime
    path:str
    total_bytes:int =Field (gt=0,description="分区总容量，单位为字节")
    used_bytes: int = Field(ge=0, description="已用空间，单位为字节")
    free_bytes: int = Field(ge=0, description="可用空间，单位为字节")
    used_percentage: float = Field(ge=0, le=100)

class CpuSnapshot(BaseModel):
    collected_at: datetime
    used_percentage:float = Field(
        ge=0,
        le=100,
        description="采样期间整机平均cpu使用率"
    )
    sample_interval_seconds: float = Field(
        gt=0,
        description="本次采样实际覆盖的时间，单位为秒",
    )

class ProcessMemoryInfo(BaseModel):
    pid: int = Field(ge=0)
    name: str | None
    rss_bytes: int = Field(ge=0)


class ProcessMemorySnapshot(BaseModel):
    collected_at: datetime
    processes: list[ProcessMemoryInfo]
    skipped_processes: int = Field(ge=0)


class SystemInfoSnapshot(BaseModel):
    collected_at: datetime
    os_name: str | None
    os_release: str | None = Field(description="操作系统发行版本，Linux 返回内核版本")
    linux_distribution: str | None = Field(description="Linux 发行版名称及版本（如可用）")
    architecture: str | None
    logical_cpu_count: int | None = Field(gt=0, description="操作系统报告的逻辑 CPU 核数")


class HttpHealthSnapshot(BaseModel):
    target: ToolTarget
    collected_at: datetime
    status_code: int | None = None
    error: Literal["timeout", "connection"] | None = None

    @property
    def healthy(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300

    @property
    def summary(self) -> str:
        if self.status_code is not None:
            return f"HTTP {self.status_code}"
        if self.error == "timeout":
            return "HTTP 健康检查超时"
        return "HTTP 健康检查无法连接目标"

    @property
    def failed(self) -> bool:
        return self.error is not None or (self.status_code is not None and 500 <= self.status_code < 600)


class HealthTargetStatus(BaseModel):
    target: ToolTarget
    status: Literal["pending", "healthy", "failed", "unexpected", "paused", "unavailable"]
    last_check: HttpHealthSnapshot | None
