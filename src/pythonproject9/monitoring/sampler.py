import asyncio
import math
import time
from datetime import datetime, timezone

import psutil

from pythonproject9.schemas.monitoring import CpuSnapshot

class CpuSampler:
    def __init__(self, interval_seconds: float = 60.0):
        if not math.isfinite(interval_seconds) or interval_seconds < 0.1:
            raise ValueError("CPU 采样间隔必须是至少 0.1 秒的有限数值。")

        self.interval_seconds = interval_seconds
        self.latest: CpuSnapshot | None = None
        self._sequence = 0
        self._new_sample = asyncio.Event()

    async def next_sample(self, after: int) -> tuple[int, CpuSnapshot]:
        while self._sequence <= after or self.latest is None:
            self._new_sample.clear()
            await self._new_sample.wait()
        return self._sequence, self.latest

    async def run(self) -> None:
        self.latest = None

        psutil.cpu_percent(interval=None)
        previous_time = time.monotonic()

        try:
            while True:
                await asyncio.sleep(self.interval_seconds)

                percentage = psutil.cpu_percent(interval=None)
                current_time = time.monotonic()

                self.latest = CpuSnapshot(
                    collected_at=datetime.now(timezone.utc),
                    used_percentage=percentage,
                    sample_interval_seconds=current_time - previous_time,
                )
                self._sequence += 1
                self._new_sample.set()

                previous_time = current_time
        finally:
            self.latest = None
