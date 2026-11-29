import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

import pythonproject9.main as main
from pythonproject9.config import AlertSettings, LLMSettings
from pythonproject9.monitoring import alerts, sampler
from pythonproject9.monitoring.alert_store import AlertStore
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.monitoring import CpuSnapshot, DiskSnapshot, MemorySnapshot, ProcessMemorySnapshot
from pythonproject9.service import alert_email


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


@pytest.mark.parametrize("saved_diagnosis", ["重启前已保存的诊断", None])
def test_restart_sends_pending_email_without_repeating_started_diagnosis(
    monkeypatch, alert_settings, llm_settings, store, saved_diagnosis
):
    memory = snapshot(93)
    store.open_alert("memory", memory.collected_at, memory.model_dump_json(), "已触发")
    alert_id = store.active_alert_id("memory")
    assert alert_id is not None
    assert store.claim_diagnosis(alert_id)
    if saved_diagnosis is not None:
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
        else:
            assert messages == []
        assert alert_settings.db_path.exists() is enabled
        assert main.app.state.cpu_sampler_task.cancelled()
        assert main.app.state.llm_client.is_closed

    asyncio.run(exercise())
