import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import pythonproject9.main as main
from pythonproject9.config import AlertSettings, DiagnosisSettings, LLMSettings
from pythonproject9.monitoring import alerts, health, sampler
from pythonproject9.monitoring.alert_store import AlertStore
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.monitoring import CpuSnapshot, DiskSnapshot, MemorySnapshot, ProcessMemorySnapshot
from pythonproject9.service import alert_email
from pythonproject9.tools import docker_checks
from pythonproject9.tools.executor import ToolExecutionError
from pythonproject9.tools.service_checks import execute_service_tool


@pytest.fixture
def alert_settings(tmp_path):
    return AlertSettings(
        _env_file=None,
        enabled=True,
        db_path=tmp_path / "data" / "alerts.sqlite3",
        smtp_host="smtp.example.test",
        email_from="monitor@example.test",
        email_to="operator@example.test",
    )


@pytest.fixture
def store(alert_settings):
    store = AlertStore(alert_settings.db_path)
    store.initialize()
    return store


@pytest.fixture
def llm_settings():
    return LLMSettings(
        _env_file=None,
        base_url="https://model.example.test/v1",
        model="test-model",
        api_key="test-key",
    )


def snapshot(percent):
    return MemorySnapshot(
        collected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        total_bytes=8 * 1024**3,
        available_bytes=512 * 1024**2,
        used_percentage=percent,
    )


async def check_memory(monitor):
    await monitor.sample_once("memory", alerts.collect_memory)
    await monitor.deliver_pending()


def disk_snapshot(percent):
    return DiskSnapshot(
        collected_at=snapshot(percent).collected_at, path=str(Path.cwd().anchor),
        total_bytes=100 * 1024**3, used_bytes=percent * 1024**3,
        free_bytes=(100 - percent) * 1024**3, used_percentage=percent,
    )


def process_snapshot(rss_mib, *, skipped=0):
    processes = [] if rss_mib is None else [
        {"pid": 101, "name": "worker", "rss_bytes": rss_mib * 1024**2},
        {"pid": 102, "name": "runner", "rss_bytes": 250 * 1024**2},
    ]
    return ProcessMemorySnapshot(
        collected_at=snapshot(90).collected_at, processes=processes, skipped_processes=skipped,
    )


def test_rule_requires_consecutive_samples_and_rearms(alert_settings):
    rule = alerts.AlertRule(
        alert_settings.memory_threshold_percent, alert_settings.memory_recovery_percent,
        alert_settings.memory_trigger_samples, alert_settings.memory_recovery_samples,
    )
    samples = [90, 91, None, 92, 89, 90, 91, 92, 99, 85, 84, 85, 84, 83, 90, 91, 92]
    transitions = [(index, rule.evaluate(value)) for index, value in enumerate(samples)]
    assert [(index, event) for index, event in transitions if event] == [
        (7, "triggered"), (13, "recovered"), (16, "triggered"),
    ]


def test_store_claims_one_active_alert_diagnosis_and_email(store):
    memory = snapshot(93)

    def open_alert(_):
        store.open_alert("memory", memory.collected_at, memory.model_dump_json(), "已触发")

    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(open_alert, range(4)))
        (pending,) = store.pending_emails("memory")
        assert sum(workers.map(store.claim_diagnosis, [pending.alert_id] * 4)) == 1
        claims = workers.map(
            store.claim_email, [pending.alert_id] * 4, ["triggered"] * 4
        )
        assert sum(claims) == 1


@pytest.mark.parametrize("model_status", [200, 500, "timeout", "no_key"])
def test_monitor_diagnoses_once_and_emails_trigger_and_recovery(
    monkeypatch, alert_settings, llm_settings, store, model_status
):
    samples = iter([90, 91, 92, 99, 90, 84, 83, 82])
    if model_status == "timeout":
        alert_settings.diagnosis_timeout_seconds = 0.1
    elif model_status == "no_key":
        llm_settings.api_key = SecretStr("")
    messages = []
    requests = []
    monkeypatch.setattr(alerts, "collect_memory", lambda: snapshot(next(samples)))

    def collect_processes(*, limit):
        assert limit == 5
        return ProcessMemorySnapshot(
            collected_at=snapshot(92).collected_at,
            processes=[{"pid": 12, "name": "example", "rss_bytes": 256 * 1024**2}],
            skipped_processes=0,
        )

    async def send_email(settings, subject, body):
        assert settings is alert_settings
        messages.append((subject, body))
        return True

    async def model(request):
        assert model_status != "no_key"
        requests.append(json.loads(request.content))
        if model_status == "timeout":
            await asyncio.Event().wait()
            pytest.fail("The diagnostic deadline must cancel the model request.")
        return httpx.Response(model_status, json={"choices": [{
            "message": {"role": "assistant", "content": "模拟诊断建议"},
            "finish_reason": "stop",
        }]})

    monkeypatch.setattr(alerts, "collect_top_memory_processes", collect_processes)
    monkeypatch.setattr(alerts, "send_alert_email", send_email)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
            lock = asyncio.Lock()
            monitor = alerts.AlertMonitor(
                alert_settings, store=store, client=client, llm_settings=llm_settings,
                model_lock=lock, cpu_sampler=CpuSampler(),
            )
            for _ in range(8):
                await check_memory(monitor)
            assert not lock.locked()

    asyncio.run(exercise())
    if model_status == "no_key":
        assert not requests
    else:
        assert len(requests) == 1
        assert "触发读数 92.0%" in requests[0]["messages"][-1]["content"]
    assert [subject for subject, _ in messages] == [
        "运维告警 | 内存使用率过高", "运维恢复 | 内存使用率已恢复",
    ]
    alarm_body = messages[0][1]
    assert "92.0%" in alarm_body
    assert "PID 12  example  RSS 256.0 MiB" in alarm_body
    expected_diagnosis = {
        200: "模拟诊断建议", 500: "自动诊断暂时不可用", "timeout": "自动诊断暂时不可用",
        "no_key": "模型 API Key 未配置",
    }
    assert expected_diagnosis[model_status] in alarm_body
    assert "83.0%" in messages[1][1]


@pytest.mark.parametrize("delivery", ["sent", "failed", "unconfirmed"])
def test_restart_preserves_event_and_avoids_repeating_alert(
    monkeypatch, alert_settings, llm_settings, store, delivery
):
    samples = iter([91, 92, 93, 95, 97, 84, 83])
    times = iter(datetime(2026, 1, 1, 0, minute, tzinfo=timezone.utc) for minute in range(7))
    emails = []
    model_calls = []

    def memory():
        return snapshot(next(samples)).model_copy(update={"collected_at": next(times)})

    async def send_email(settings, subject, body):
        emails.append(subject)
        if "恢复" in subject:
            return True
        if delivery == "unconfirmed":
            raise asyncio.CancelledError
        return delivery == "sent"

    def model(request):
        model_calls.append(request)
        return httpx.Response(200, json={"choices": [{
            "message": {"role": "assistant", "content": "诊断结果已保存"},
            "finish_reason": "stop",
        }]})

    monkeypatch.setattr(alerts, "collect_memory", memory)
    monkeypatch.setattr(alerts, "collect_top_memory_processes", lambda **kwargs: (
        ProcessMemorySnapshot(collected_at=snapshot(93).collected_at, processes=[], skipped_processes=0)
    ))
    monkeypatch.setattr(alerts, "send_alert_email", send_email)

    def create_monitor(client, store):
        return alerts.AlertMonitor(
            alert_settings, store=store, client=client, llm_settings=llm_settings,
            model_lock=asyncio.Lock(), cpu_sampler=CpuSampler(),
        )

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
            first = create_monitor(client, store)
            await check_memory(first)
            await check_memory(first)
            if delivery == "unconfirmed":
                with pytest.raises(asyncio.CancelledError):
                    await check_memory(first)
            else:
                await check_memory(first)

        original_id = store.active_alert_id("memory")
        assert original_id is not None
        reopened = AlertStore(alert_settings.db_path)
        reopened.initialize()
        async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
            restarted = create_monitor(client, reopened)
            for _ in range(3):
                await check_memory(restarted)
                assert reopened.active_alert_id("memory") == original_id
            assert len(emails) == 1
            await check_memory(restarted)
        assert reopened.active_alert_id("memory") is None

    asyncio.run(exercise())

    assert len(model_calls) == 1
    assert emails == ["运维告警 | 内存使用率过高", "运维恢复 | 内存使用率已恢复"]
    with closing(sqlite3.connect(alert_settings.db_path)) as db:
        events = db.execute("""
            SELECT triggered_at, trigger_metrics, diagnosis, recovered_at, recovery_metrics
            FROM alert_events
            """).fetchall()
        statuses = dict(db.execute("SELECT transition, status FROM alert_emails"))
    assert len(events) == 1
    triggered_at, trigger_metrics, diagnosis, recovered_at, recovery_metrics = events[0]
    assert datetime.fromisoformat(triggered_at).minute == 2
    assert json.loads(trigger_metrics)["used_percentage"] == 93
    assert diagnosis == "诊断结果已保存"
    assert datetime.fromisoformat(recovered_at).minute == 6
    assert json.loads(recovery_metrics)["used_percentage"] == 83
    assert statuses == {"triggered": delivery, "recovered": "sent"}


@pytest.mark.parametrize("saved_diagnosis, stored_task", [
    ("重启前已保存的诊断", False), (None, False), ("从任务记录恢复的诊断", True),
])
def test_restart_sends_pending_email_without_repeating_started_diagnosis(
    monkeypatch, alert_settings, llm_settings, store, saved_diagnosis, stored_task,
):
    memory = snapshot(93)
    store.open_alert("memory", memory.collected_at, memory.model_dump_json(), "已触发")
    alert_id = store.active_alert_id("memory")
    assert alert_id is not None
    assert store.claim_diagnosis(alert_id)
    if stored_task:
        task_id = uuid4()
        store.diagnoses.start(task_id, "alert", alert_id, token_budget=65536, timeout_seconds=20)
        store.diagnoses.finish(task_id, "succeeded", 10, answer=saved_diagnosis)
    elif saved_diagnosis is not None:
        store.save_diagnosis(alert_id, saved_diagnosis)

    messages = []

    async def send_email(settings, subject, body):
        messages.append(body)
        return True

    def unexpected_model_call(request):
        pytest.fail("A previously started diagnosis must not be repeated on restart.")

    monkeypatch.setattr(alerts, "collect_memory", lambda: memory)
    monkeypatch.setattr(alerts, "collect_top_memory_processes", lambda **kwargs: (
        ProcessMemorySnapshot(collected_at=memory.collected_at, processes=[], skipped_processes=0)
    ))
    monkeypatch.setattr(alerts, "send_alert_email", send_email)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_model_call)) as client:
            restarted = alerts.AlertMonitor(
                alert_settings, store=AlertStore(alert_settings.db_path), client=client,
                llm_settings=llm_settings, model_lock=asyncio.Lock(), cpu_sampler=CpuSampler(),
            )
            await check_memory(restarted)
            await check_memory(restarted)

    asyncio.run(exercise())
    assert len(messages) == 1
    assert (saved_diagnosis or "暂无可用结果") in messages[0]
    if stored_task:
        assert str(task_id) in messages[0]
    assert store.pending_emails("memory") == []


def test_metric_alerts_recover_independently(monkeypatch, alert_settings, llm_settings, store):
    emails = []
    requests = []

    async def send_email(settings, subject, body):
        emails.append((subject, body))
        return True

    def model(request):
        requests.append(json.loads(request.content)["messages"][-1]["content"])
        return httpx.Response(200, json={"choices": [{
            "message": {"role": "assistant", "content": "模拟诊断"}, "finish_reason": "stop",
        }]})

    monkeypatch.setattr(alerts, "send_alert_email", send_email)
    monkeypatch.setattr(alerts, "collect_top_memory_processes", lambda **kwargs: process_snapshot(2200))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
            monitor = alerts.AlertMonitor(
                alert_settings, store=store, client=client, llm_settings=llm_settings,
                model_lock=asyncio.Lock(), cpu_sampler=CpuSampler(),
            )
            for _ in range(3):
                await monitor.record_sample("memory", snapshot(93))
                await monitor.record_sample("disk", disk_snapshot(93))
                await monitor.record_sample("process", process_snapshot(2200))
                await monitor.record_sample("cpu", CpuSnapshot(
                    collected_at=snapshot(93).collected_at, used_percentage=93, sample_interval_seconds=60,
                ))
            await monitor.deliver_pending()
            await monitor.record_sample("process", process_snapshot(1200))
            await monitor.record_sample("process", process_snapshot(None, skipped=3))
            await monitor.record_sample("process", process_snapshot(1200))
            for _ in range(2):
                await monitor.record_sample("disk", disk_snapshot(80))
            await monitor.deliver_pending()
            assert len(emails) == 5
            await monitor.record_sample("process", process_snapshot(1200))
            await monitor.deliver_pending()

    asyncio.run(exercise())

    assert len(requests) == 4
    assert [subject for subject, _ in emails] == [
        "运维告警 | 内存使用率过高", "运维告警 | 磁盘使用率过高",
        "运维告警 | 单进程内存占用过高", "运维告警 | CPU 使用率过高",
        "运维恢复 | 磁盘使用率已恢复", "运维恢复 | 单进程内存占用已恢复",
    ]
    assert "剩余空间 7.00 GiB" in emails[1][1]
    assert "PID 101  worker  RSS 2200.0 MiB" in emails[2][1]
    assert "采样时长 60.0 秒" in emails[3][1]
    with closing(sqlite3.connect(alert_settings.db_path)) as db:
        records = db.execute("SELECT rule_key, recovered_at IS NOT NULL FROM alert_events").fetchall()
    assert {key.partition(":")[0]: recovered for key, recovered in records} == {
        "memory": 0, "disk": 1, "process": 1, "cpu": 0,
    }


def test_cpu_alert_counts_distinct_sampler_updates(monkeypatch, alert_settings, llm_settings, store):
    monkeypatch.setattr(sampler.psutil, "cpu_percent", lambda **kwargs: 95)
    sample_times = iter((0.0, 60.0, 120.0, 180.0))
    monkeypatch.setattr(sampler, "time", SimpleNamespace(monotonic=lambda: next(sample_times)))

    async def exercise():
        ticks = asyncio.Queue()
        processed = asyncio.Queue()

        async def wait_for_tick(interval):
            await ticks.get()

        monkeypatch.setattr(sampler, "asyncio", SimpleNamespace(sleep=wait_for_tick, Event=asyncio.Event))
        cpu_sampler = CpuSampler()
        async with httpx.AsyncClient() as client:
            monitor = alerts.AlertMonitor(
                alert_settings, store=store, client=client, llm_settings=llm_settings,
                model_lock=asyncio.Lock(), cpu_sampler=cpu_sampler,
            )
            record = monitor.record_sample

            async def observe(kind, snapshot):
                await record(kind, snapshot)
                processed.put_nowait(snapshot)

            monkeypatch.setattr(monitor, "record_sample", observe)
            tasks = [asyncio.create_task(cpu_sampler.run()), asyncio.create_task(monitor._watch_cpu())]
            try:
                for expected_active in (False, False, True):
                    ticks.put_nowait(None)
                    sample = await asyncio.wait_for(processed.get(), timeout=2)
                    assert cpu_sampler.latest is sample
                    assert (store.active_alert_id("cpu") is not None) is expected_active
                    await asyncio.sleep(0)
                    assert processed.empty()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(exercise())
    (email,) = store.pending_emails("cpu")
    assert email.transition == "triggered"


@pytest.mark.parametrize("enabled", [True, False])
def test_alert_monitor_follows_application_lifecycle(monkeypatch, llm_settings, alert_settings, enabled):
    alert_settings.enabled = enabled
    alert_settings.memory_trigger_samples = 1
    alert_settings.disk_trigger_samples = 1
    alert_settings.process_trigger_samples = 1
    alert_settings.cpu_trigger_samples = 1
    monkeypatch.setattr(main, "LLMSettings", lambda: llm_settings)
    monkeypatch.setattr(main, "AlertSettings", lambda: alert_settings)
    monkeypatch.setattr(main, "CPU_SAMPLE_INTERVAL_SECONDS", 0.1)
    monkeypatch.setattr(sampler.psutil, "cpu_percent", lambda **kwargs: 95)
    monkeypatch.setattr(alerts, "collect_memory", lambda: snapshot(94))
    monkeypatch.setattr(alerts, "collect_disk", lambda path: disk_snapshot(92))
    monkeypatch.setattr(alerts, "collect_top_memory_processes", lambda **kwargs: process_snapshot(2200))

    def model(request):
        return httpx.Response(200, json={"choices": [{
            "message": {"role": "assistant", "content": "后台诊断结果"},
            "finish_reason": "stop",
        }]})

    def create_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(model), **kwargs)

    monkeypatch.setattr(main, "httpx", SimpleNamespace(AsyncClient=create_client))

    async def exercise():
        loop = asyncio.get_running_loop()
        delivered = asyncio.Event()
        messages = []

        def send_smtp(settings, subject, body):
            messages.append((subject, body))
            if len(messages) == 4:
                loop.call_soon_threadsafe(delivered.set)

        monkeypatch.setattr(alert_email, "_send_smtp", send_smtp)
        async with main.app.router.lifespan_context(main.app):
            task = main.app.state.alert_task
            if enabled:
                await asyncio.wait_for(delivered.wait(), timeout=5)
                assert task is not None and not task.done()
            else:
                assert task is None
        if enabled:
            assert task.cancelled()
            assert len(messages) == 4
            assert {subject for subject, _ in messages} == {
                "运维告警 | 内存使用率过高", "运维告警 | 磁盘使用率过高",
                "运维告警 | 单进程内存占用过高", "运维告警 | CPU 使用率过高",
            }
            assert all("后台诊断结果" in body for _, body in messages)
            assert all("诊断任务 ID：" in body for _, body in messages)
        else:
            assert messages == []
        with closing(sqlite3.connect(alert_settings.db_path)) as db:
            tasks = db.execute("SELECT source, alert_id, status FROM diagnosis_tasks").fetchall()
        assert len(tasks) == (4 if enabled else 0)
        assert all(source == "alert" and alert_id and status == "succeeded" for source, alert_id, status in tasks)
        assert main.app.state.cpu_sampler_task.cancelled()
        assert main.app.state.llm_client.is_closed

    asyncio.run(exercise())


def _docker_state(container_id, name, *, project=None, service=None, oneoff=None):
    return json.dumps({
        "id": container_id, "name": "/" + name, "status": "restarting", "restarting": True,
        "restart_count": 2, "exit_code": 137, "oom_killed": True, "health": None,
        "started_at": "2026-01-01T12:34:56.123456789Z", "finished_at": "2026-01-01T12:35:00Z",
        "project": project, "service": service, "oneoff": oneoff, "unexpected": "private configuration",
    })


@pytest.mark.parametrize("docker_access", [None, "available", "denied"])
def test_background_http_health_alert_diagnoses_and_recovers(
    monkeypatch, llm_settings, alert_settings, docker_access,
):
    # Accelerate the production polling loop without changing its sample counts.
    alert_settings.sample_interval_seconds = 0.02
    monkeypatch.setattr(main, "LLMSettings", lambda: llm_settings)
    monkeypatch.setattr(main, "AlertSettings", lambda: alert_settings)
    monkeypatch.setattr(main, "DiagnosisSettings", lambda: DiagnosisSettings(
        _env_file=None, health_urls={
            "web": "http://127.0.0.1:8080/health",
            "api": "http://127.0.0.1:8090/health",
        }, docker_targets={"web": "docker-web"} if docker_access else {},
    ))
    monkeypatch.setattr(alerts, "collect_memory", lambda: snapshot(45))
    monkeypatch.setattr(alerts, "collect_disk", lambda path: disk_snapshot(40))
    monkeypatch.setattr(alerts, "collect_top_memory_processes", lambda **kwargs: process_snapshot(100))
    monkeypatch.setattr(main, "CPU_SAMPLE_INTERVAL_SECONDS", 3600)
    web_results = iter([
        503, 404, httpx.ConnectError("refused"), httpx.ReadTimeout("not responding"), 503, 503,
    ])
    recovery_results = iter([200, 302, 200, 204])
    allow_recovery = asyncio.Event()
    probed_ports = set()
    questions = []
    messages = []
    docker_commands = []
    trigger_log_window = []

    def endpoint(request):
        assert request.method == "GET"
        assert request.url.path == "/health"
        probed_ports.add(request.url.port)
        if request.url.port == 8090:
            return httpx.Response(200)
        result = next(web_results, None)
        if result is None:
            result = next(recovery_results, 204) if allow_recovery.is_set() else 503
        if isinstance(result, httpx.HTTPError):
            raise result
        return httpx.Response(result)

    def model(request):
        payload = json.loads(request.content)
        questions.append(next(message["content"] for message in payload["messages"] if message["role"] == "user"))
        answer = "模拟健康检查诊断"
        if docker_access:
            tools = {tool["function"]["name"]: tool["function"]["parameters"] for tool in payload["tools"]}
            assert tools["get_docker_status"]["properties"]["target"]["enum"] == ["web"]
            results = [json.loads(message["content"]) for message in payload["messages"] if message["role"] == "tool"]
            assert len(results) == 2
            assert "sensitive" not in request.content.decode()
        if docker_access == "denied":
            assert all("error" in result for result in results)
            answer = "健康检查返回 503，容器证据暂不可用。"
        elif docker_access == "available":
            status, logs = results
            assert status["containers"][0]["oom_killed"] is True
            assert logs["containers"][0]["excerpt"].count("memory exhausted") == 1
            answer = json.dumps({
                "observations": ["健康检查返回 HTTP 503，容器正在重启"],
                "possible_causes": [{
                    "description": "容器退出与内存耗尽有关",
                    "evidence_ids": ["HTTP-TRIGGER", status["evidence_id"], logs["evidence_id"]],
                }],
                "verification_steps": ["核对容器内存限制"],
            })
        return httpx.Response(200, json={"choices": [{
            "message": {"role": "assistant", "content": answer},
            "finish_reason": "stop",
        }]})

    async def docker_command(*args, byte_limit, include_stderr=False):
        assert docker_access, "An unconfigured health target must not invoke Docker"
        docker_commands.append(args[2])
        assert args[:2] == ("docker", "container")
        if args[2] == "inspect":
            assert args[-2:] == ("--", "docker-web")
            assert ".Config.Env" not in args[4]
            if docker_access == "denied":
                return 1, "permission denied: sensitive daemon details", False
            return 0, _docker_state("a" * 64, "docker-web"), False
        assert args[2] == "logs"
        assert args[-2:] == ("--", "a" * 64)
        assert include_stderr
        trigger_log_window.extend(args[args.index(flag) + 1] for flag in ("--since", "--until"))
        return 0, (
            "2026-01-01T12:34:56.000000000Z memory exhausted password=sensitive-first\n"
            "2026-01-01T12:34:57.000000000Z memory exhausted password=sensitive-second\n"
        ), False

    monkeypatch.setattr(health, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(endpoint), **kwargs),
        TimeoutException=httpx.TimeoutException, HTTPError=httpx.HTTPError,
    ))
    monkeypatch.setattr(main, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(model), **kwargs),
    ))
    monkeypatch.setattr(docker_checks, "read_command", docker_command)

    async def exercise():
        loop = asyncio.get_running_loop()
        notified = asyncio.Event()
        recovered = asyncio.Event()
        finish_email = AlertStore.finish_email

        async def send_email(settings, subject, body):
            messages.append((subject, body))
            return True

        def finish_and_notify(store, alert_id, transition, sent):
            finish_email(store, alert_id, transition, sent)
            event = recovered if transition == "recovered" else notified
            loop.call_soon_threadsafe(event.set)

        monkeypatch.setattr(alerts, "send_alert_email", send_email)
        monkeypatch.setattr(AlertStore, "finish_email", finish_and_notify)
        async with main.app.router.lifespan_context(main.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://testserver",
            ) as client:
                await asyncio.wait_for(notified.wait(), timeout=5)
                task_id = messages[0][1].rsplit("诊断任务 ID：", 1)[1].strip()
                active_response = await client.get("/api/monitoring/alerts", params={"status": "active"})
                assert active_response.status_code == 200
                [active] = active_response.json()["items"]
                assert (active["status"], active["target"], active["trigger_result"]) == ("active", "web", "HTTP 503")
                assert active["task_id"] == task_id
                assert active["recovered_at"] is None
                targets = (await client.get("/api/monitoring/health")).json()
                assert [(row["target"], row["status"]) for row in targets] == [("api", "healthy"), ("web", "failed")]
                assert targets[1]["last_check"]["status_code"] == 503
                detail = await client.get(f"/api/diagnosis/{task_id}")
                assert detail.status_code == 200
                assert detail.json()["alert_id"] == active["alert_id"]
                if docker_access == "available":
                    response = await client.get(f"/api/diagnosis/{task_id}/events")
                    assert response.status_code == 200
                    assert '"kind":"alert_snapshot"' in response.text
                    assert '"tool":"get_docker_status"' in response.text
                    assert '"tool":"get_docker_logs"' in response.text
                    assert "event: stream_end" in response.text
                    assert "sensitive" not in response.text

                allow_recovery.set()
                await asyncio.wait_for(recovered.wait(), timeout=5)
                assert (await client.get("/api/monitoring/alerts", params={"status": "active"})).json()["items"] == []
                recovered_response = await client.get("/api/monitoring/alerts", params={"status": "recovered"})
                assert recovered_response.status_code == 200
                [closed] = recovered_response.json()["items"]
                assert closed == (active | {"status": "recovered", "recovered_at": closed["recovered_at"]})
                assert datetime.fromisoformat(closed["recovered_at"]) >= datetime.fromisoformat(active["triggered_at"])
                targets = (await client.get("/api/monitoring/health")).json()
                assert targets[1]["status"] == "healthy"
                assert targets[1]["last_check"]["status_code"] == 204
        assert main.app.state.alert_task.cancelled()

    asyncio.run(exercise())
    assert probed_ports == {8080, 8090}
    assert len(questions) == 1
    assert "web" in questions[0] and "HTTP 503" in questions[0]
    assert [subject for subject, _ in messages] == [
        "运维告警 | web HTTP 健康检查失败", "运维恢复 | web HTTP 健康检查已恢复",
    ]
    assert "连续 3 次失败" in messages[0][1] and "HTTP 503" in messages[0][1]
    assert "连续 2 次成功" in messages[1][1] and "HTTP 204" in messages[1][1]
    with closing(sqlite3.connect(alert_settings.db_path)) as db:
        rows = db.execute("""
            SELECT rule_key, trigger_metrics, recovery_metrics, task_id, source, status
            FROM alert_events JOIN diagnosis_tasks ON alert_events.id = diagnosis_tasks.alert_id
        """).fetchall()
    assert len(rows) == 1
    rule_key, triggered, recovered, task_id, source, status = rows[0]
    assert rule_key == "http_health:web"
    assert (json.loads(triggered)["status_code"], json.loads(recovered)["status_code"]) == (503, 204)
    assert (source, status) == ("alert", "succeeded")
    assert task_id in messages[0][1]
    if docker_access == "denied":
        assert docker_commands == ["inspect", "inspect"]
        assert "容器证据暂不可用" in messages[0][1]
        assert "sensitive" not in messages[0][1]
    elif docker_access == "available":
        assert docker_commands == ["inspect", "inspect", "logs"]
        assert "内存耗尽" in messages[0][1]
        task = AlertStore(alert_settings.db_path).diagnoses.get(UUID(task_id))
        assert task is not None
        assert task.report is not None
        assert task.report.possible_causes[0].evidence_ids == ["HTTP-TRIGGER", "E1", "E2"]
        snapshot_event = next(event for event in task.events if event.kind == "alert_snapshot")
        assert snapshot_event.details["status_code"] == 503
        assert "sensitive" not in task.model_dump_json()
        trigger_time = datetime.fromisoformat(json.loads(triggered)["collected_at"])
        since, until = map(datetime.fromisoformat, trigger_log_window)
        assert since == trigger_time - timedelta(minutes=5)
        assert trigger_time <= until <= trigger_time + timedelta(minutes=5)


def test_alert_history_filters_and_paginates_existing_rows_when_monitor_disabled(
    monkeypatch, alert_settings, store,
):
    alert_settings.enabled = False
    monkeypatch.setattr(main, "AlertSettings", lambda: alert_settings)
    triggered = snapshot(93)
    store.open_alert("memory", triggered.collected_at, triggered.model_dump_json(), "内存告警")
    memory_id = store.active_alert_id("memory")
    assert memory_id is not None
    store.recover_alert(memory_id, triggered.collected_at + timedelta(minutes=2), "{}", "内存恢复")
    store.open_alert("disk:/", triggered.collected_at, "{}", "磁盘告警")
    disk_id = store.active_alert_id("disk:/")
    assert disk_id is not None
    task_id = uuid4()
    store.diagnoses.start(task_id, "alert", disk_id, token_budget=65536, timeout_seconds=30)
    store.diagnoses.finish(task_id, "succeeded", 100, answer="磁盘诊断")

    with TestClient(main.app) as client:
        assert main.app.state.alert_task is None
        path = "/api/monitoring/alerts"
        page = client.get(path, params={"limit": 1}).json()
        assert page["next_before_id"] == disk_id
        [disk] = page["items"]
        assert (disk["status"], disk["kind"], disk["target"], disk["task_id"]) == (
            "active", "disk", "/", str(task_id),
        )
        second = client.get(path, params={"limit": 1, "before_id": disk_id}).json()
        assert second["next_before_id"] is None
        [memory] = second["items"]
        assert (memory["alert_id"], memory["status"], memory["summary"], memory["task_id"]) == (
            memory_id, "recovered", "内存告警", None,
        )
        assert client.get(path, params={"status": "recovered"}).json()["items"] == [memory]
        assert client.get(path, params={"status": "unknown"}).status_code == 422
        assert client.get(path, params={"before_id": str(2**63)}).status_code == 422


def test_overview_lists_configured_targets_when_polling_is_paused(monkeypatch):
    monkeypatch.setattr(main, "DiagnosisSettings", lambda: DiagnosisSettings(
        _env_file=None, health_urls={"web": "http://127.0.0.1:9000/health"},
    ))
    with TestClient(main.app) as client:
        assert client.get("/api/monitoring/health").json() == [
            {"target": "web", "status": "paused", "last_check": None},
        ]


def test_compose_inspection_rechecks_project_service_and_oneoff(monkeypatch):
    async def docker_command(*args, byte_limit):
        assert args[:2] == ("docker", "container")
        first, second, third, fourth = (char * 64 for char in "abcd")
        if args[2] == "ls":
            assert "label=com.docker.compose.project=app" in args
            assert "label=com.docker.compose.service=web" in args
            return 0, "\n".join((first, second, third, fourth)), False
        assert args[2] == "inspect"
        assert args[-3:] == (first, second, third)
        return 0, "\n".join((
            _docker_state(first, "app-web-1", project="app", service="web"),
            _docker_state(second, "app-db-1", project="app", service="db"),
            _docker_state(third, "app-web-run", project="app", service="web", oneoff="True"),
        )), False

    monkeypatch.setattr(docker_checks, "read_command", docker_command)
    settings = DiagnosisSettings(_env_file=None, docker_targets={"web": {"project": "app", "service": "web"}})
    with pytest.raises(ToolExecutionError, match="允许列表"):
        asyncio.run(execute_service_tool("get_docker_status", '{"target":"db"}', settings))
    result = json.loads(asyncio.run(execute_service_tool("get_docker_status", '{"target":"web"}', settings)))
    assert result["partial"] is True
    [container] = result["containers"]
    assert container["name"] == "app-web-1"
    assert "project" not in container and "unexpected" not in container
