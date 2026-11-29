import platform
from datetime import datetime,timezone
from pathlib import Path

import psutil

from pythonproject9.schemas.monitoring import (
    DiskSnapshot,
    MemorySnapshot,
    ProcessMemoryInfo,
    ProcessMemorySnapshot,
    SystemInfoSnapshot,
)

def collect_memory() -> MemorySnapshot:
    mem = psutil.virtual_memory()
    return MemorySnapshot(
        collected_at = datetime.now(timezone.utc),
        total_bytes = mem.total,
        available_bytes = mem.available,
        used_percentage = mem.percent,
    )

def collect_disk(path: Path) -> DiskSnapshot:
    disk = psutil.disk_usage(str(path))
    return DiskSnapshot(
        collected_at = datetime.now(timezone.utc),
        path = str(path),
        total_bytes = disk.total,
        used_bytes= disk.used,
        free_bytes= disk.free,
        used_percentage= disk.percent
    )

def collect_top_memory_processes(
    limit: int = 10,
) -> ProcessMemorySnapshot:
    if not 1 <= limit <= 50:
        raise ValueError("返回进程数量必须在 1 到 50 之间。")

    processes: list[ProcessMemoryInfo] = []
    skipped_processes = 0

    for process in psutil.process_iter():
        try:
            info = process.as_dict(
                attrs=["pid", "name", "memory_info"],
                ad_value=None,
            )

            memory_info = info["memory_info"]
            if memory_info is None:
                skipped_processes += 1
                continue

            processes.append(
                ProcessMemoryInfo(
                    pid=info["pid"],
                    name=info["name"],
                    rss_bytes=memory_info.rss,
                )
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            skipped_processes += 1

    processes.sort(
        key=lambda item: (-item.rss_bytes, item.pid),
    )

    return ProcessMemorySnapshot(
        collected_at=datetime.now(timezone.utc),
        processes=processes[:limit],
        skipped_processes=skipped_processes,
    )


def collect_system_info() -> SystemInfoSnapshot:
    os_name = platform.system() or None
    linux_distribution = None
    if os_name == "Linux":
        try:
            release_info = platform.freedesktop_os_release()
        except (OSError, UnicodeError):
            # A minimal Linux installation may lack readable distribution metadata.
            pass
        else:
            linux_distribution = release_info.get("PRETTY_NAME") or release_info.get("NAME") or None

    return SystemInfoSnapshot(
        collected_at=datetime.now(timezone.utc),
        os_name=os_name,
        os_release=platform.release() or None,
        linux_distribution=linux_distribution,
        architecture=platform.machine() or None,
        logical_cpu_count=psutil.cpu_count(logical=True),
    )
