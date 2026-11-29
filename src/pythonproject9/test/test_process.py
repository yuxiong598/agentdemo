from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from pythonproject9.main import app
from pythonproject9.monitoring import collector


def test_processes_sorted_and_unreadable_skipped(monkeypatch):
    def make_process(pid, rss):
        info = {
            "pid": pid,
            "name": f"process-{pid}",
            "memory_info": SimpleNamespace(rss=rss),
        }
        process = Mock()
        process.as_dict.return_value = info
        return process

    missing_memory = Mock()
    missing_memory.as_dict.return_value = {
        "pid": 4,
        "name": None,
        "memory_info": None,
    }

    denied = Mock()
    denied.as_dict.side_effect = collector.psutil.AccessDenied(pid=5)

    exited = Mock()
    exited.as_dict.side_effect = collector.psutil.NoSuchProcess(pid=6)

    fake_processes = [
        make_process(3, 300),
        denied,
        make_process(1, 100),
        missing_memory,
        exited,
        make_process(2, 300),
    ]

    monkeypatch.setattr(
        collector.psutil,
        "process_iter",
        lambda: iter(fake_processes),
    )

    with TestClient(app) as client:
        response = client.get(
            "/api/monitoring/processes",
            params={"limit": 2},
        )

    assert response.status_code == 200
    data = response.json()

    assert [item["pid"] for item in data["processes"]] == [2, 3]
    assert [item["rss_bytes"] for item in data["processes"]] == [300, 300]
    assert data["skipped_processes"] == 3
    assert "collected_at" in data

@pytest.mark.parametrize("limit", ["0", "51", "abc"])
def test_processes_invalid_limit(monkeypatch, limit):
    def unexpected_scan():
        pytest.fail("参数无效时不应开始遍历进程。")

    monkeypatch.setattr(
        collector.psutil,
        "process_iter",
        unexpected_scan,
    )

    with TestClient(app) as client:
        response = client.get(
            "/api/monitoring/processes",
            params={"limit": limit},
        )

    assert response.status_code == 422