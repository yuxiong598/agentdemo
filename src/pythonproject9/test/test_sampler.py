import asyncio
from contextlib import suppress

from pythonproject9.monitoring import sampler as sampler_module
from pythonproject9.monitoring.sampler import CpuSampler

def test_cpu_sampler_updates_and_cleans_up(monkeypatch):
    calls = []

    def fake_cpu_percent(interval=None):
        calls.append(interval)

        if len(calls) == 1:
            return 99.0

        if len(calls) == 2:
            return 25.0

        return 50.0

    monkeypatch.setattr(
        sampler_module.psutil,
        "cpu_percent",
        fake_cpu_percent,
    )

    async def check_sampler():
        sampler = CpuSampler(interval_seconds=0.1)
        task = asyncio.create_task(sampler.run())

        async def wait_for_percentage(expected):
            while True:
                snapshot = sampler.latest
                if snapshot is not None:
                    if snapshot.used_percentage == expected:
                        return snapshot

                await asyncio.sleep(0.01)

        try:
            await asyncio.sleep(0)

            assert len(calls) == 1
            assert sampler.latest is None

            first = await asyncio.wait_for(
                wait_for_percentage(25.0),
                timeout=3.0,
            )
            assert first.sample_interval_seconds > 0
            assert first.collected_at.utcoffset() is not None

            second = await asyncio.wait_for(
                wait_for_percentage(50.0),
                timeout=3.0,
            )
            assert second is not first
            assert second.collected_at >= first.collected_at
            assert all(interval is None for interval in calls)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        assert task.cancelled()
        assert sampler.latest is None

    asyncio.run(check_sampler())