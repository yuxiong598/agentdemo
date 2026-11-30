import asyncio
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from pythonproject9.monitoring import collector
from pythonproject9.schemas.monitoring import MemorySnapshot, ProcessMemorySnapshot
from pythonproject9.schemas.tools import (
    EmptyToolArguments,
    MemoryToolArguments,
    ProcessToolArguments,
)
from pythonproject9.tools import diagnostic_output, executor
from pythonproject9.tools.registry import TOOL_DEFINITIONS


def test_execute_memory_tool(monkeypatch):
    snapshot = MemorySnapshot(
        collected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        total_bytes=8 * 1024**3,
        available_bytes=4 * 1024**3,
        used_percentage=50.0,
    )
    calls = []

    def collect_memory():
        calls.append(True)
        return snapshot

    monkeypatch.setattr(executor, "collect_memory", collect_memory)
    result = executor.execute_tool("get_memory", "{}")
    assert json.loads(result) == snapshot.model_dump(mode="json")
    assert len(calls) == 1


@pytest.fixture
def forbid_collection(monkeypatch):
    def unexpected_collection():
        pytest.fail("Rejected tool calls must not collect system data.")
    monkeypatch.setattr(executor, "collect_memory", unexpected_collection)


@pytest.mark.parametrize("arguments", [
    "{", "[]", "null", '{"path": "/"}', '"text"', '{"command": "arbitrary"}',
])
def test_rejects_invalid_arguments(forbid_collection, arguments):
    with pytest.raises(executor.ToolExecutionError) as caught:
        executor.execute_tool("get_memory", arguments)
    assert str(caught.value) == "内存查询工具参数不合法。"


@pytest.mark.parametrize("name", ["get_network", "__import__"])
def test_rejects_unknown_tool(forbid_collection, name):
    with pytest.raises(executor.ToolExecutionError) as caught:
        executor.execute_tool(name, "{}")
    assert str(caught.value) == "不支持的工具名称。"


def test_rejects_oversized_arguments(forbid_collection):
    # Valid JSON with excess whitespace must still be rejected by the size limit.
    arguments = " " * 2047 + "{}"
    with pytest.raises(executor.ToolExecutionError) as caught:
        executor.execute_tool("get_memory", arguments)
    assert str(caught.value) == "工具参数过长。"


def test_tool_definitions_match_argument_models():
    expected = {
        "get_memory": MemoryToolArguments,
        "get_disk": EmptyToolArguments,
        "get_cpu": EmptyToolArguments,
        "get_top_memory_processes": ProcessToolArguments,
        "get_system_info": EmptyToolArguments,
    }
    assert len(TOOL_DEFINITIONS) == len(expected)
    for definition in TOOL_DEFINITIONS:
        assert definition["type"] == "function"
        function = definition["function"]
        assert function["parameters"] == expected.pop(function["name"]).model_json_schema()
        assert function["parameters"]["additionalProperties"] is False


@pytest.mark.parametrize("arguments", ['{"path": "/other"}', '{"limit": 1}'])
def test_disk_tool_rejects_model_supplied_paths(monkeypatch, arguments):
    def unexpected_collection(path):
        pytest.fail("Invalid disk arguments must be rejected before collection.")

    monkeypatch.setattr(executor, "collect_disk", unexpected_collection)
    with pytest.raises(executor.ToolExecutionError, match="磁盘查询工具参数不合法"):
        executor.execute_tool("get_disk", arguments)


def test_disk_collection_failure_is_a_tool_error(monkeypatch):
    def unavailable(path):
        raise PermissionError("private diagnostic detail")

    monkeypatch.setattr(executor, "collect_disk", unavailable)
    with pytest.raises(executor.ToolExecutionError, match="暂时无法采集该工具所需的系统信息"):
        executor.execute_tool("get_disk", "{}")


@pytest.mark.parametrize("arguments", [
    '{"limit": 0}', '{"limit": 51}', '{"limit": "5"}', '{"limit": true}',
    '{"limit": 1.5}', '{"limit": null}', '{"sort": "cpu"}',
])
def test_process_tool_rejects_invalid_arguments(monkeypatch, arguments):
    def unexpected_collection(limit):
        pytest.fail("Invalid process arguments must be rejected before collection.")

    monkeypatch.setattr(executor, "collect_top_memory_processes", unexpected_collection)
    with pytest.raises(executor.ToolExecutionError, match="进程查询工具参数不合法"):
        executor.execute_tool("get_top_memory_processes", arguments)


@pytest.mark.parametrize(("arguments", "limit"), [("{}", 10), ('{"limit": 50}', 50)])
def test_process_tool_passes_limit_to_collector(monkeypatch, arguments, limit):
    snapshot = ProcessMemorySnapshot(
        collected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        processes=[],
        skipped_processes=0,
    )
    collected_limits = []

    def collect(limit):
        collected_limits.append(limit)
        return snapshot

    monkeypatch.setattr(executor, "collect_top_memory_processes", collect)
    result = executor.execute_tool("get_top_memory_processes", arguments)
    assert json.loads(result) == snapshot.model_dump(mode="json")
    assert collected_limits == [limit]


@pytest.mark.parametrize(
    ("os_name", "release", "machine", "cpu_count", "distribution"),
    [
        ("Windows", "11", "AMD64", 8, None),
        ("Linux", "6.8.0", "aarch64", 4, "Example Linux 12"),
        ("Linux", "6.8.0", "", None, None),
    ],
)
def test_system_info_tool_collects_host_environment(
    monkeypatch, os_name, release, machine, cpu_count, distribution
):
    def os_release():
        assert os_name == "Linux"
        if distribution is None:
            raise FileNotFoundError("No OS release metadata")
        return {"PRETTY_NAME": distribution}

    def count_cpus(*, logical):
        assert logical
        return cpu_count

    monkeypatch.setattr(collector, "platform", SimpleNamespace(
        system=lambda: os_name,
        release=lambda: release,
        machine=lambda: machine,
        freedesktop_os_release=os_release,
    ))
    monkeypatch.setattr(collector.psutil, "cpu_count", count_cpus)

    before = datetime.now(timezone.utc)
    result = json.loads(executor.execute_tool("get_system_info", "{}"))
    after = datetime.now(timezone.utc)

    assert before <= datetime.fromisoformat(result.pop("collected_at")) <= after
    assert result == {
        "os_name": os_name,
        "os_release": release,
        "linux_distribution": distribution,
        "architecture": machine or None,
        "logical_cpu_count": cpu_count,
    }


def test_system_info_tool_rejects_target_argument(monkeypatch):
    def unexpected_collection():
        pytest.fail("Invalid arguments must be rejected before system collection.")

    monkeypatch.setattr(executor, "collect_system_info", unexpected_collection)
    with pytest.raises(executor.ToolExecutionError, match="系统环境查询工具参数不合法"):
        executor.execute_tool("get_system_info", '{"host": "other-server"}')


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_command_output_cap_excludes_incomplete_line(stream):
    async def run():
        async with asyncio.timeout(5):
            return await diagnostic_output.read_command(
                sys.executable, "-c", f"import sys; sys.{stream}.write('ready\\n' + 'x' * 1000000)",
                byte_limit=16, include_stderr=stream == "stderr",
            )

    assert asyncio.run(run()) == (0, "ready", True)
