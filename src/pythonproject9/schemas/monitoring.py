from pydantic import BaseModel,Field
from datetime import datetime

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
