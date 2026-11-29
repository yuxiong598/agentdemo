from datetime import datetime, timezone

import pytest

from pythonproject9.router import monitoring as monitoring_router

from types import SimpleNamespace

from fastapi.testclient import TestClient

from pythonproject9.main import app
from pythonproject9.monitoring import collector
import asyncio

import pythonproject9.main as main_module
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.monitoring import CpuSnapshot


def test_read_memory(monkeypatch):
    def fake_virtual_memory():
        return SimpleNamespace(
            total=8 * 1024**3,
            available=4 * 1024**3,
            percent=50.0,
        )

    monkeypatch.setattr(
        collector.psutil,
        "virtual_memory",
        fake_virtual_memory,
    )

    with TestClient(app) as client:
        response = client.get("/api/monitoring/memory")

    assert response.status_code == 200

    data = response.json()
    assert data["total_bytes"] == 8 * 1024**3
    assert data["available_bytes"] == 4 * 1024**3
    assert data["used_percentage"] == 50.0
    assert "collected_at" in data


def test_read_disk(monkeypatch, tmp_path):
    configured_path = tmp_path / "monitored"
    calls = []

    def fake_disk_usage(path):
        calls.append(path)
        return SimpleNamespace(
            total=100 * 1024**3,
            used=40 * 1024**3,
            free=60 * 1024**3,
            percent=40.0,
        )

    monkeypatch.setattr(monitoring_router, "DISK_PATH", configured_path)
    monkeypatch.setattr(collector.psutil, "disk_usage", fake_disk_usage)

    started_at = datetime.now(timezone.utc)
    with TestClient(app) as client:
        response = client.get("/api/monitoring/disk")
    finished_at = datetime.now(timezone.utc)

    assert response.status_code == 200
    data = response.json()
    assert calls == [str(configured_path)]
    assert data["path"] == str(configured_path)
    assert data["total_bytes"] == 100 * 1024**3
    assert data["used_bytes"] == 40 * 1024**3
    assert data["free_bytes"] == 60 * 1024**3
    assert data["used_percentage"] == 40.0
    assert "collect_at" not in data
    collected_at = datetime.fromisoformat(data["collected_at"])
    assert collected_at.utcoffset() is not None
    assert started_at <= collected_at <= finished_at


@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError])
def test_read_disk_unavailable(monkeypatch, tmp_path, error_type):
    configured_path = tmp_path / "private-disk"
    calls = []

    def fake_disk_usage(path):
        calls.append(path)
        raise error_type("private diagnostic detail")

    monkeypatch.setattr(monitoring_router, "DISK_PATH", configured_path)
    monkeypatch.setattr(collector.psutil, "disk_usage", fake_disk_usage)

    with TestClient(app) as client:
        response = client.get("/api/monitoring/disk")

    assert calls == [str(configured_path)]
    assert response.status_code == 503
    assert response.json() == {"detail": "暂时无法读取配置的磁盘信息。"}

def test_cpu_preparing_and_shutdown(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "CPU_SAMPLE_INTERVAL_SECONDS",
        3600.0,
    )

    with TestClient(app) as client:
        task = app.state.cpu_sampler_task
        sampler = app.state.cpu_sampler

        response = client.get("/api/monitoring/cpu")

        assert response.status_code == 503
        assert response.json() == {
            "detail": "CPU 正在准备首次采样，请稍后重试。"
        }
        assert sampler.latest is None
        assert not task.done()

    assert task.cancelled()
    assert sampler.latest is None

def test_cpu_returns_latest_snapshot(monkeypatch):
    expected = CpuSnapshot(
        collected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        used_percentage=25.0,
        sample_interval_seconds=60.0,
    )

    async def fake_run(self):
        self.latest = expected
        try:
            await asyncio.Event().wait()
        finally:
            self.latest = None

    monkeypatch.setattr(CpuSampler, "run", fake_run)

    with TestClient(app) as client:
        task = app.state.cpu_sampler_task
        sampler = app.state.cpu_sampler

        response = client.get("/api/monitoring/cpu")

        assert response.status_code == 200
        assert response.json() == expected.model_dump(mode="json")
        assert not task.done()

    assert task.cancelled()
    assert sampler.latest is None



