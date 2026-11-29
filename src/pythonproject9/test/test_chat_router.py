import asyncio
import json
from contextlib import suppress
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import pythonproject9.main as main_module
from pythonproject9.config import LLMSettings
from pythonproject9.schemas.monitoring import CpuSnapshot, SystemInfoSnapshot


@pytest.fixture
def model_backend(monkeypatch):
    settings = LLMSettings(
        _env_file=None,
        base_url="https://model.example.test/v1",
        model="test-model",
        api_key=SecretStr("test-key"),
        timeout_seconds=5,
        max_output_tokens=128,
    )
    backend = SimpleNamespace(
        settings=settings,
        calls=[],
        clients=[],
        status_code=200,
        responses=[],
        timeout=False,
        started=None,
        release=None,
    )

    async def handle_request(request):
        backend.calls.append(request)
        assert str(request.url) == "https://model.example.test/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        if backend.started is not None:
            backend.started.set()
            await asyncio.wait_for(backend.release.wait(), timeout=3)
        if backend.timeout:
            raise httpx.ReadTimeout("Simulated timeout", request=request)
        if backend.responses:
            return httpx.Response(backend.status_code, json=backend.responses.pop(0))
        return httpx.Response(backend.status_code, json={
            "choices": [{
                "message": {"role": "assistant", "content": "Test reply"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        })

    def create_client(**kwargs):
        assert kwargs["timeout"] == settings.timeout_seconds
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request), **kwargs
        )
        backend.clients.append(client)
        return client

    monkeypatch.setattr(main_module, "LLMSettings", lambda: settings)
    # Replace only main.py's module reference, preserving HTTPX in the tests.
    monkeypatch.setattr(main_module, "httpx", SimpleNamespace(AsyncClient=create_client))
    monkeypatch.setattr(main_module, "CPU_SAMPLE_INTERVAL_SECONDS", 3600.0)
    return backend


@pytest.fixture
def chat_client(model_backend):
    with TestClient(main_module.app) as client:
        yield client
    assert all(client.is_closed for client in model_backend.clients)
    assert main_module.app.state.cpu_sampler_task.cancelled()
    assert main_module.app.state.cpu_sampler.latest is None
    assert not main_module.app.state.chat_lock.locked()


def test_chat_success(chat_client, model_backend):
    response = chat_client.post("/api/chat", json={"question": "  Explain CPU usage  "})

    assert response.status_code == 200
    assert response.json() == {
        "answer": "Test reply",
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    }
    assert len(model_backend.calls) == 1
    body = json.loads(model_backend.calls[0].content)
    assert body["messages"][1] == {"role": "user", "content": "Explain CPU usage"}
    assert len(model_backend.clients) == 1


@pytest.mark.parametrize("payload", [
    {}, {"question": ""}, {"question": "   "},
    {"question": "x" * 1001}, {"question": 42},
])
def test_chat_rejects_invalid_question(chat_client, model_backend, payload):
    response = chat_client.post("/api/chat", json=payload)
    assert response.status_code == 422
    assert model_backend.calls == []


@pytest.mark.parametrize("key", ["", "   "])
def test_chat_without_key(chat_client, model_backend, key):
    model_backend.settings.api_key = SecretStr(key)
    response = chat_client.post("/api/chat", json={"question": "Test"})
    assert response.status_code == 503
    assert response.json() == {"detail": "尚未配置模型 API Key。"}
    assert model_backend.calls == []


@pytest.mark.parametrize("failure, message", [
    ("http", "模型服务返回 HTTP 500。"),
    ("timeout", "模型请求超时。"),
])
def test_chat_upstream_error(chat_client, model_backend, failure, message):
    if failure == "http":
        model_backend.status_code = 500
    else:
        model_backend.timeout = True
    response = chat_client.post("/api/chat", json={"question": "Test"})
    assert response.status_code == 502
    assert response.json() == {"detail": message}
    assert len(model_backend.calls) == 1
    assert not main_module.app.state.chat_lock.locked()


def test_chat_recovers_after_failure(chat_client, model_backend):
    model_backend.status_code = 500
    assert chat_client.post("/api/chat", json={"question": "First"}).status_code == 502
    model_backend.status_code = 200
    assert chat_client.post("/api/chat", json={"question": "Second"}).status_code == 200
    assert len(model_backend.calls) == 2
    assert len(model_backend.clients) == 1


@pytest.mark.parametrize("first_path, second_path", [
    ("/api/chat", "/api/chat"),
    ("/api/chat", "/api/diagnosis"),
    ("/api/diagnosis", "/api/chat"),
    ("/api/diagnosis", "/api/diagnosis"),
])
def test_chat_concurrent_request_is_rejected(model_backend, first_path, second_path):
    async def check_requests():
        model_backend.started = asyncio.Event()
        model_backend.release = asyncio.Event()
        async with main_module.app.router.lifespan_context(main_module.app):
            transport = httpx.ASGITransport(app=main_module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                first = asyncio.create_task(client.post(first_path, json={"question": "First"}))
                try:
                    await asyncio.wait_for(model_backend.started.wait(), timeout=3)
                    assert main_module.app.state.chat_lock.locked()
                    second = await client.post(second_path, json={"question": "Second"})
                    assert second.status_code == 429
                    expected_detail = (
                        "已有问答任务正在执行，请稍后重试。"
                        if second_path == "/api/chat"
                        else "已有模型任务正在执行，请稍后重试。"
                    )
                    assert second.json() == {"detail": expected_detail}
                    assert len(model_backend.calls) == 1
                    model_backend.release.set()
                    assert (await asyncio.wait_for(first, timeout=3)).status_code == 200
                    assert not main_module.app.state.chat_lock.locked()
                finally:
                    model_backend.release.set()
                    first.cancel()
                    with suppress(asyncio.CancelledError):
                        await first
        assert all(client.is_closed for client in model_backend.clients)
        assert main_module.app.state.cpu_sampler_task.cancelled()

    asyncio.run(check_requests())


def test_lifespan_closes_shared_client(model_backend):
    with TestClient(main_module.app):
        shared_client = main_module.app.state.llm_client
        task = main_module.app.state.cpu_sampler_task
        assert not shared_client.is_closed
        assert not task.done()
    assert shared_client.is_closed
    assert task.cancelled()
    assert main_module.app.state.cpu_sampler.latest is None


def test_diagnosis_direct_answer_runs_graph(chat_client, model_backend, monkeypatch):
    from pythonproject9.agent import graph

    request_chat_completion = graph.request_chat_completion
    graph_calls = []

    async def record_graph_call(client, settings, messages, *, tools):
        graph_calls.append(messages)
        return await request_chat_completion(client, settings, messages, tools=tools)

    monkeypatch.setattr(graph, "request_chat_completion", record_graph_call)

    response = chat_client.post("/api/diagnosis", json={"question": "Explain memory"})

    assert response.status_code == 200
    assert response.json() == {
        "answer": "Test reply",
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    }
    assert len(model_backend.calls) == len(graph_calls) == 1
    assert graph_calls[0][-1] == {"role": "user", "content": "Explain memory"}


def test_diagnosis_tool_round_trip(chat_client, model_backend, monkeypatch):
    from pythonproject9.monitoring import collector

    tool = {
        "id": "memory_001", "type": "function",
        "function": {"name": "get_memory", "arguments": "{}"},
    }
    usage = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
    model_backend.responses = [
        {"choices": [{
            "message": {"role": "assistant", "content": None, "tool_calls": [tool]},
            "finish_reason": "tool_calls",
        }], "usage": usage},
        {"choices": [{
            "message": {"role": "assistant", "content": "Memory usage is 50%."},
            "finish_reason": "stop",
        }], "usage": usage},
    ]
    collections = []

    def virtual_memory():
        collections.append(True)
        return SimpleNamespace(total=8 * 1024**3, available=4 * 1024**3, percent=50.0)

    monkeypatch.setattr(collector.psutil, "virtual_memory", virtual_memory)
    response = chat_client.post("/api/diagnosis", json={"question": "Check current memory"})
    assert response.status_code == 200
    assert response.json() == {
        "answer": "Memory usage is 50%.", "finish_reason": "stop",
        "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
    }
    assert collections == [True]
    assert len(model_backend.calls) == 2
    body = json.loads(model_backend.calls[1].content)
    assert body["messages"][2]["tool_calls"] == [tool]
    result = body["messages"][3]
    assert result["role"] == "tool"
    assert result["tool_call_id"] == "memory_001"
    evidence = json.loads(result["content"])
    assert evidence["used_percentage"] == 50.0
    assert evidence["available_bytes"] == 4 * 1024**3
    assert "collected_at" in evidence
    assert not main_module.app.state.chat_lock.locked()


def test_diagnosis_returns_all_tool_results_over_two_rounds(
    chat_client, model_backend, monkeypatch, tmp_path
):
    from pythonproject9.monitoring import collector
    from pythonproject9.tools import executor

    cpu = CpuSnapshot(
        collected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        used_percentage=30.0,
        sample_interval_seconds=60.0,
    )
    main_module.app.state.cpu_sampler.latest = cpu
    system_info = SystemInfoSnapshot(
        collected_at=cpu.collected_at,
        os_name="Linux",
        os_release="6.8.0",
        linux_distribution="Example Linux 12",
        architecture="aarch64",
        logical_cpu_count=4,
    )
    monkeypatch.setattr(executor, "collect_system_info", lambda: system_info)
    disk_path = tmp_path / "monitored"
    monkeypatch.setattr(executor, "DISK_PATH", disk_path)

    def disk_usage(path):
        assert path == str(disk_path)
        return SimpleNamespace(total=1000, used=400, free=600, percent=40.0)

    def process(pid, rss):
        def as_dict(**kwargs):
            return {"pid": pid, "name": f"process-{pid}", "memory_info": SimpleNamespace(rss=rss)}

        return SimpleNamespace(as_dict=as_dict)

    monkeypatch.setattr(collector.psutil, "disk_usage", disk_usage)
    monkeypatch.setattr(collector.psutil, "virtual_memory", lambda: SimpleNamespace(
        total=1000, available=500, percent=50.0
    ))
    monkeypatch.setattr(collector.psutil, "process_iter", lambda: [process(1, 100), process(2, 200)])

    def tool_response(calls):
        tool_calls = [
            {"id": name, "type": "function", "function": {"name": name, "arguments": arguments}}
            for name, arguments in calls
        ]
        return {"choices": [{
            "message": {"role": "assistant", "tool_calls": tool_calls},
            "finish_reason": "tool_calls",
        }]}

    model_backend.responses = [
        tool_response([("get_disk", "{}"), ("get_cpu", "{}"), ("get_system_info", "{}")]),
        tool_response([("get_memory", "{}"), ("get_top_memory_processes", '{"limit": 1}')]),
    ]

    response = chat_client.post("/api/diagnosis", json={"question": "Check system health"})

    assert response.status_code == 200
    assert response.json() == {"answer": "Test reply", "finish_reason": "stop", "usage": None}
    first, second, third = [json.loads(call.content) for call in model_backend.calls]
    tool_names = {"get_disk", "get_cpu", "get_memory", "get_top_memory_processes", "get_system_info"}
    assert {tool["function"]["name"] for tool in first["tools"]} == tool_names
    assert [message["tool_call_id"] for message in second["messages"] if message["role"] == "tool"] == [
        "get_disk", "get_cpu", "get_system_info"
    ]
    evidence = {
        item["tool_call_id"]: json.loads(item["content"])
        for item in third["messages"] if item["role"] == "tool"
    }
    assert evidence.keys() == tool_names
    assert all("collected_at" in item for item in evidence.values())
    assert evidence["get_disk"]["path"] == str(disk_path)
    assert evidence["get_disk"]["free_bytes"] == 600
    assert evidence["get_cpu"] == cpu.model_dump(mode="json")
    assert evidence["get_system_info"] == system_info.model_dump(mode="json")
    assert evidence["get_memory"]["available_bytes"] == 500
    assert evidence["get_top_memory_processes"]["processes"] == [
        {"pid": 2, "name": "process-2", "rss_bytes": 200}
    ]


def test_diagnosis_reports_cpu_not_ready_to_model(chat_client, model_backend):
    model_backend.responses = [{"choices": [{
        "message": {"role": "assistant", "tool_calls": [{
            "id": "cpu", "type": "function",
            "function": {"name": "get_cpu", "arguments": "{}"},
        }]},
        "finish_reason": "tool_calls",
    }]}]

    response = chat_client.post("/api/diagnosis", json={"question": "Check CPU"})

    assert response.status_code == 200
    assert len(model_backend.calls) == 2
    tool_message = json.loads(model_backend.calls[1].content)["messages"][-1]
    assert tool_message["tool_call_id"] == "cpu"
    assert json.loads(tool_message["content"]) == {"error": "当前无可用 CPU 采样，请稍后重试。"}


@pytest.mark.parametrize("payload", [{}, {"question": "   "}, {"question": "x" * 1001}])
def test_diagnosis_invalid_question(chat_client, model_backend, payload):
    response = chat_client.post("/api/diagnosis", json=payload)
    assert response.status_code == 422
    assert model_backend.calls == []


def test_diagnosis_without_key(chat_client, model_backend):
    model_backend.settings.api_key = SecretStr("")
    response = chat_client.post("/api/diagnosis", json={"question": "Test"})
    assert response.status_code == 503
    assert response.json() == {"detail": "尚未配置模型 API Key。"}
    assert model_backend.calls == []


def test_diagnosis_recovers_after_model_error(chat_client, model_backend):
    model_backend.status_code = 500
    response = chat_client.post("/api/diagnosis", json={"question": "Test"})
    assert response.status_code == 502
    assert response.json() == {"detail": "模型服务返回 HTTP 500。"}
    assert not main_module.app.state.chat_lock.locked()
    model_backend.status_code = 200
    assert chat_client.post("/api/diagnosis", json={"question": "Retry"}).status_code == 200
    assert len(model_backend.calls) == 2


def test_diagnosis_duplicate_calls_do_not_execute(chat_client, model_backend, monkeypatch):
    from pythonproject9.agent import loop

    tool = {
        "id": "duplicate", "type": "function",
        "function": {"name": "get_memory", "arguments": "{}"},
    }
    model_backend.responses = [{"choices": [{
        "message": {"role": "assistant", "content": None, "tool_calls": [tool, tool]},
        "finish_reason": "tool_calls",
    }]}]

    def unexpected_execution(name, arguments, *, cpu_snapshot=None):
        pytest.fail("Invalid batch must be rejected before executing tools.")

    monkeypatch.setattr(loop, "execute_tool", unexpected_execution)
    response = chat_client.post("/api/diagnosis", json={"question": "Test"})
    assert response.status_code == 503
    assert response.json() == {"detail": "模型返回了重复的工具调用 ID。"}
    assert not main_module.app.state.chat_lock.locked()


def test_diagnosis_total_timeout_releases_lock(chat_client, model_backend, monkeypatch):
    from pythonproject9.agent.runner import run_graph_agent
    from pythonproject9.router import diagnosis

    async def short_agent(client, settings, request, *, cpu_sampler):
        return await run_graph_agent(
            client, settings, request, total_timeout_seconds=0.1, cpu_sampler=cpu_sampler
        )

    monkeypatch.setattr(diagnosis, "run_graph_agent", short_agent)
    # The backend deliberately waits, and the Agent's outer deadline cancels it.
    model_backend.started = asyncio.Event()
    model_backend.release = asyncio.Event()
    response = chat_client.post("/api/diagnosis", json={"question": "Test"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Agent 任务总耗时超过限制。"}
    assert len(model_backend.calls) == 1
    assert not main_module.app.state.chat_lock.locked()

