import asyncio
import json
from contextlib import suppress
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import pythonproject9.main as main_module
from pythonproject9.config import DiagnosisSettings, KnowledgeSettings, LLMSettings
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
    assert {item.pop("evidence_id") for item in evidence.values()} == {"E1", "E2", "E3", "E4", "E5"}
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
    from pythonproject9.service import diagnosis

    async def short_agent(client, settings, request, **kwargs):
        return await run_graph_agent(
            client, settings, request, **(kwargs | {"total_timeout_seconds": 0.1}),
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
    task = chat_client.get("/api/diagnosis/" + response.headers["X-Diagnosis-Task-ID"]).json()
    assert task["status"] == "timed_out"
    assert task["events"][-1]["kind"] == "task_finished"


def test_service_503_diagnosis_persists_redacted_evidence(chat_client, model_backend, monkeypatch):
    from pythonproject9.monitoring import health
    from pythonproject9.tools import service_checks

    main_module.app.state.diagnosis.settings = DiagnosisSettings(
        _env_file=None, services={"web": "web.service"}, journal_units={"web": "web.service"},
        health_urls={"web": "http://127.0.0.1:8080/health"},
    )

    class UnreadBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("Health checks must not read response bodies")
            yield b""

    def health_endpoint(request):
        assert request.method == "GET"
        assert str(request.url) == "http://127.0.0.1:8080/health"
        assert "Authorization" not in request.headers
        return httpx.Response(503, stream=UnreadBody())

    def create_client(**kwargs):
        assert kwargs == {"trust_env": False, "follow_redirects": False}
        return httpx.AsyncClient(transport=httpx.MockTransport(health_endpoint), **kwargs)

    async def systemd_command(*args, byte_limit):
        assert args[-1] == "web.service"
        assert byte_limit <= 65536
        if args[0] == "systemctl":
            return 0, "LoadState=loaded\nActiveState=failed\nExecMainStatus=1\n", False
        assert args[:2] == ("journalctl", "--quiet")
        return 0, (
            'connection failed password="first value"\n'
            'connection failed password="second value"\n'
            'Authorization: Bearer upstream-key\n'
        ), False

    monkeypatch.setattr(health, "httpx", SimpleNamespace(AsyncClient=create_client))
    monkeypatch.setattr(service_checks, "read_command", systemd_command)
    tools = ["get_service_status", "check_http_health", "get_service_logs"]
    usage = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
    model_backend.responses = [
        {"choices": [{
            "message": {"role": "assistant", "tool_calls": [
                {"id": name, "type": "function", "function": {
                    "name": name, "arguments": '{"target":"web"}',
                }} for name in tools
            ]},
            "finish_reason": "tool_calls",
        }], "usage": usage},
        {"choices": [{
            "message": {"role": "assistant", "content": json.dumps({
                "observations": ["健康端点返回 503"],
                "possible_causes": [{"description": "服务启动失败", "evidence_ids": ["E1", "E3", "E99"]}],
                "verification_steps": ["检查服务启动配置"],
            })},
            "finish_reason": "stop",
        }], "usage": usage},
    ]

    response = chat_client.post("/api/diagnosis", json={"question": "检查 web 为何返回 503"})
    assert response.status_code == 200
    assert "503" in response.json()["answer"]
    task = chat_client.get("/api/diagnosis/" + response.headers["X-Diagnosis-Task-ID"]).json()
    assert (task["source"], task["status"]) == ("manual", "succeeded")
    assert task["usage"] == {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60}
    assert task["elapsed_ms"] >= 0
    assert task["report"]["possible_causes"][0]["evidence_ids"] == ["E1", "E3"]
    assert [item["tool"] for item in task["report"]["evidence"]] == tools
    assert all(item["collected_at"] for item in task["report"]["evidence"])
    outcomes = [event["details"] for event in task["events"] if event["kind"] == "tool_finished"]
    assert outcomes[0]["result"]["ActiveState"] == "failed"
    assert outcomes[1]["result"]["status_code"] == 503
    assert outcomes[2]["result"]["excerpt"] == (
        "connection failed password=[REDACTED]\nAuthorization: [REDACTED]"
    )
    assert task["events"][-1]["details"]["status"] == "succeeded"
    for secret in ("first value", "second value", "upstream-key"):
        assert secret not in json.dumps(task)
        assert secret.encode() not in model_backend.calls[1].content


def test_service_targets_and_per_tool_timeout(chat_client, model_backend, monkeypatch):
    from pythonproject9.tools import service_checks

    main_module.app.state.diagnosis.settings = DiagnosisSettings(
        _env_file=None, health_urls={"web": "http://127.0.0.1:8080/health"}, tool_timeout_seconds=0.01,
    )
    attempts = []

    async def slow_check(target, url):
        attempts.append(url)
        await asyncio.sleep(1)
        pytest.fail("The tool should have been cancelled")

    monkeypatch.setattr(service_checks, "probe_http_health", slow_check)
    model_backend.responses = [{"choices": [{
        "message": {"role": "assistant", "tool_calls": [
            {"id": target, "type": "function", "function": {
                "name": "check_http_health", "arguments": json.dumps({"target": target}),
            }} for target in ("other", "web")
        ]},
        "finish_reason": "tool_calls",
    }]}]
    response = chat_client.post("/api/diagnosis", json={"question": "检查两个健康端点"})
    assert response.status_code == 200
    assert attempts == ["http://127.0.0.1:8080/health"]
    task = chat_client.get("/api/diagnosis/" + response.headers["X-Diagnosis-Task-ID"]).json()
    outcomes = [event["details"] for event in task["events"] if event["kind"] == "tool_finished"]
    assert [outcome["status"] for outcome in outcomes] == ["failed", "timed_out"]
    assert task["report"]["evidence"] == []


def test_diagnosis_budget_preflight_denies_model_call(chat_client, model_backend):
    main_module.app.state.diagnosis.settings = DiagnosisSettings(_env_file=None, token_budget=10)
    response = chat_client.post("/api/diagnosis", json={"question": "检查内存"})
    assert response.status_code == 503
    assert model_backend.calls == []
    task = chat_client.get("/api/diagnosis/" + response.headers["X-Diagnosis-Task-ID"]).json()
    assert task["status"] == "failed"
    assert task["usage"] is None
    assert "Token 预算不足" in task["error"]


def test_usage_missing_reserves_budget_and_retains_completed_tool_events(chat_client, model_backend):
    from pythonproject9.agent.runner import build_initial_state
    from pythonproject9.schemas.chat import ChatRequest
    from pythonproject9.tools.registry import TOOL_DEFINITIONS

    question = "检查内存"
    messages = build_initial_state(ChatRequest(question=question), structured=True)["messages"]
    request_bytes = len(json.dumps(
        {"messages": messages, "tools": TOOL_DEFINITIONS}, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8"))
    output_cap = model_backend.settings.max_output_tokens
    main_module.app.state.diagnosis.settings = DiagnosisSettings(
        _env_file=None, token_budget=request_bytes + 64 + output_cap + 1,
    )
    model_backend.responses = [{"choices": [{
        "message": {"role": "assistant", "tool_calls": [{
            "id": "memory", "type": "function", "function": {"name": "get_memory", "arguments": "{}"},
        }]},
        "finish_reason": "tool_calls",
    }]}]
    response = chat_client.post("/api/diagnosis", json={"question": question})
    assert response.status_code == 503
    assert len(model_backend.calls) == 1
    task = chat_client.get("/api/diagnosis/" + response.headers["X-Diagnosis-Task-ID"]).json()
    assert task["usage"] is None
    usage_event = next(event["details"] for event in task["events"] if event["kind"] == "model_finished")
    assert usage_event["usage"] is None
    assert usage_event["budget_charged_tokens"] == task["token_budget"] - 1
    assert any(event["kind"] == "tool_finished" for event in task["events"])


def _sse_records(body):
    records = []
    for item in body.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in item.splitlines() if ": " in line)
        if "event" in fields:
            records.append((fields["event"], fields.get("id"), json.loads(fields["data"])))
    return records


def test_async_diagnosis_returns_id_then_streams_and_replays_after_cursor(model_backend):
    async def exercise():
        model_backend.started = asyncio.Event()
        model_backend.release = asyncio.Event()
        async with main_module.app.router.lifespan_context(main_module.app):
            transport = httpx.ASGITransport(app=main_module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                submitted = await client.post("/api/diagnosis/tasks", json={"question": "检查内存"})
                assert submitted.status_code == 202
                task_id = submitted.json()["task_id"]
                task_url = f"/api/diagnosis/{task_id}"
                assert submitted.headers["Location"] == task_url
                assert submitted.headers["X-Diagnosis-Task-ID"] == task_id
                await asyncio.wait_for(model_backend.started.wait(), timeout=2)
                running = (await client.get(task_url)).json()
                assert running["status"] == "running"
                assert [event["kind"] for event in running["events"]] == ["task_started", "model_started"]
                busy = await client.post("/api/diagnosis/tasks", json={"question": "另一个任务"})
                assert busy.status_code == 429

                replay = asyncio.create_task(client.get(task_url + "/events"))
                model_backend.release.set()
                response = await asyncio.wait_for(replay, timeout=3)
                assert response.headers["content-type"].startswith("text/event-stream")
                assert response.headers["cache-control"] == "no-cache"
                full = _sse_records(response.text)
                assert [event[2]["kind"] for event in full[:-1]] == [
                    "task_started", "model_started", "model_finished", "task_finished",
                ]
                assert full[-1] == ("stream_end", None, {"status": "succeeded"})

                resumed = await client.get(
                    task_url + "/events", params={"after": full[0][1]}, headers={"Last-Event-ID": full[1][1]},
                )
                assert _sse_records(resumed.text) == full[2:]
                refreshed = await client.get(task_url + "/events", params={"after": full[-2][1]})
                assert _sse_records(refreshed.text) == [full[-1]]
                detail = (await client.get(task_url)).json()
                assert detail["answer"] == "Test reply"
                assert [event["sequence"] for event in detail["events"]] == [int(item[1]) for item in full[:-1]]
                assert len(model_backend.calls) == 1

    asyncio.run(exercise())


def test_async_diagnosis_shutdown_records_cancellation_and_releases_lock(model_backend):
    async def exercise():
        model_backend.started = asyncio.Event()
        model_backend.release = asyncio.Event()
        async with main_module.app.router.lifespan_context(main_module.app):
            transport = httpx.ASGITransport(app=main_module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                response = await client.post("/api/diagnosis/tasks", json={"question": "检查内存"})
                await asyncio.wait_for(model_backend.started.wait(), timeout=2)
        task_id = UUID(response.json()["task_id"])
        task = await asyncio.to_thread(main_module.app.state.diagnosis.store.get, task_id)
        assert task.status == "cancelled"
        assert task.events[-1].kind == "task_finished"
        assert not main_module.app.state.chat_lock.locked()

    asyncio.run(exercise())


def test_diagnosis_events_validates_task_and_cursor(chat_client):
    task_url = f"/api/diagnosis/{uuid4()}/events"
    assert chat_client.get(task_url).status_code == 404
    assert chat_client.get(task_url, headers={"Last-Event-ID": "invalid"}).status_code == 422
    assert chat_client.get(task_url, params={"after": str(2**63)}).status_code == 422


def test_diagnosis_report_persists_runbook_citations(monkeypatch, model_backend, tmp_path):
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    (runbooks / "web.md").write_text("# HTTP 503\n\n## 服务验证\n\n核对上游健康地址。", encoding="utf-8")
    monkeypatch.setattr(main_module, "KnowledgeSettings", lambda: KnowledgeSettings(_env_file=None, directory=runbooks))
    model_backend.responses = [{"choices": [{
        "message": {"role": "assistant", "content": json.dumps({
            "observations": ["正在排查 HTTP 503。"],
            "possible_causes": [{"description": "上游状态需验证", "evidence_ids": ["K1", "K88"]}],
            "verification_steps": ["检查健康地址"],
        })},
        "finish_reason": "stop",
    }]}]
    with TestClient(main_module.app) as client:
        response = client.post("/api/diagnosis", json={"question": "排查 HTTP 503"})
        assert response.status_code == 200
        task_url = "/api/diagnosis/" + response.headers["X-Diagnosis-Task-ID"]
        task = client.get(task_url).json()
        assert task["report"]["sources"] == [{"evidence_id": "K1", "path": "web.md", "section": "HTTP 503 / 服务验证"}]
        assert task["report"]["possible_causes"][0]["evidence_ids"] == ["K1"]
        assert "核对上游健康地址" in json.loads(model_backend.calls[0].content)["messages"][1]["content"]
        assert '"kind":"knowledge_source"' in client.get(task_url + "/events").text

