import asyncio
import logging
import os
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from uuid import uuid4

import httpx
import psutil
from pydantic import ValidationError

from pythonproject9.config import AlertSettings, DiagnosisSettings, DISK_PATH, LLMSettings
from pythonproject9.monitoring.alert_store import AlertStore, AlertTransition, PendingAlertEmail
from pythonproject9.monitoring.collector import collect_disk, collect_memory, collect_top_memory_processes
from pythonproject9.monitoring.health import probe_http_health
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.chat import ChatRequest
from pythonproject9.schemas.monitoring import (
    CpuSnapshot, DiskSnapshot, HttpHealthSnapshot, MemorySnapshot, ProcessMemorySnapshot,
)
from pythonproject9.service.alert_email import send_alert_email
from pythonproject9.service.diagnosis import DiagnosisService


logger = logging.getLogger(__name__)
MIB = 1024**2
GIB = 1024**3
type AlertSnapshot = MemorySnapshot | DiskSnapshot | CpuSnapshot | ProcessMemorySnapshot | HttpHealthSnapshot


@dataclass(frozen=True)
class AlertMetric:
    label: str
    unit: str
    snapshot_model: type[AlertSnapshot]
    diagnosis_prompt: str


METRICS = {
    "memory": AlertMetric("内存使用率", "%", MemorySnapshot, "请查询内存占用最高的进程。"),
    "disk": AlertMetric("磁盘使用率", "%", DiskSnapshot, "请核实配置分区的使用率和剩余空间。"),
    "cpu": AlertMetric(
        "CPU 使用率", "%", CpuSnapshot,
        "请核实最新 CPU 采样，区分整机 CPU 负载与进程内存用量。",
    ),
    "process": AlertMetric(
        "单进程内存占用", " MiB", ProcessMemorySnapshot,
        "请查询常驻内存占用最高的进程，依据 PID 和 RSS 说明观察结果。",
    ),
    "http_health": AlertMetric(
        "HTTP 健康检查", "", HttpHealthSnapshot,
        "请用 check_http_health 重新检查该目标，并根据可用证据说明故障表现。",
    ),
}


def _reading(snapshot: AlertSnapshot) -> float | None:
    if isinstance(snapshot, HttpHealthSnapshot):
        if snapshot.failed:
            return 1
        return 0 if snapshot.healthy else None
    if isinstance(snapshot, ProcessMemorySnapshot):
        maximum = max((process.rss_bytes for process in snapshot.processes), default=None)
        if maximum is None:
            return None if snapshot.skipped_processes else 0.0
        return maximum / MIB
    return snapshot.used_percentage


def _process_details(snapshot: ProcessMemorySnapshot) -> str:
    lines = [f"进程内存采集时间 {snapshot.collected_at.isoformat()}"]
    for process in snapshot.processes:
        name = " ".join((process.name or "").split()) or "名称未知"
        lines.append(f"PID {process.pid}  {name}  RSS {process.rss_bytes / MIB:.1f} MiB")
    if not snapshot.processes:
        lines.append("本次采集没有返回可读的进程内存记录。")
    if snapshot.skipped_processes:
        lines.append(f"跳过 {snapshot.skipped_processes} 个无法读取的进程")
    return "\n".join(lines)


def _format_metrics(snapshot: AlertSnapshot) -> str:
    collected_at = f"采集时间 {snapshot.collected_at.isoformat()}\n"
    match snapshot:
        case MemorySnapshot():
            return (
                f"{collected_at}内存使用率 {snapshot.used_percentage:.1f}%\n"
                f"可用内存 {snapshot.available_bytes / GIB:.2f} GiB\n"
                f"总内存 {snapshot.total_bytes / GIB:.2f} GiB"
            )
        case DiskSnapshot():
            path = " ".join(snapshot.path.splitlines())
            return (
                f"{collected_at}监控分区 {path}\n"
                f"磁盘使用率 {snapshot.used_percentage:.1f}%\n"
                f"剩余空间 {snapshot.free_bytes / GIB:.2f} GiB\n"
                f"总容量 {snapshot.total_bytes / GIB:.2f} GiB"
            )
        case CpuSnapshot():
            return (
                f"{collected_at}CPU 使用率 {snapshot.used_percentage:.1f}%\n"
                f"采样时长 {snapshot.sample_interval_seconds:.1f} 秒"
            )
        case ProcessMemorySnapshot():
            return _process_details(snapshot)
        case HttpHealthSnapshot():
            return f"{collected_at}健康检查目标 {snapshot.target}\n探测结果 {snapshot.summary}"


@dataclass
class AlertRule:
    threshold: float
    recovery_threshold: float
    trigger_samples: int
    recovery_samples: int
    active: bool = field(default=False, init=False)
    _consecutive: int = field(default=0, init=False)

    def restore_active(self, active: bool) -> None:
        if self.active != active:
            self.active = active
            self._consecutive = 0

    def evaluate(self, reading: float | None) -> AlertTransition | None:
        if reading is None:
            self._consecutive = 0
            return None

        if self.active:
            meets_threshold = reading < self.recovery_threshold
            needed = self.recovery_samples
        else:
            meets_threshold = reading >= self.threshold
            needed = self.trigger_samples

        self._consecutive = self._consecutive + 1 if meets_threshold else 0
        if self._consecutive < needed:
            return None

        self._consecutive = 0
        self.active = not self.active
        return "triggered" if self.active else "recovered"


class AlertMonitor:
    def __init__(
        self,
        settings: AlertSettings,
        *,
        store: AlertStore,
        client: httpx.AsyncClient,
        llm_settings: LLMSettings,
        model_lock: asyncio.Lock,
        cpu_sampler: CpuSampler,
        diagnosis: DiagnosisService | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._disk_path = DISK_PATH
        self._disk_rule_key = f"disk:{os.path.normcase(os.path.abspath(self._disk_path))}"
        self._rules = {
            "memory": AlertRule(
                settings.memory_threshold_percent, settings.memory_recovery_percent,
                settings.memory_trigger_samples, settings.memory_recovery_samples,
            ),
            "disk": AlertRule(
                settings.disk_threshold_percent, settings.disk_recovery_percent,
                settings.disk_trigger_samples, settings.disk_recovery_samples,
            ),
            "cpu": AlertRule(
                settings.cpu_threshold_percent, settings.cpu_recovery_percent,
                settings.cpu_trigger_samples, settings.cpu_recovery_samples,
            ),
            "process": AlertRule(
                settings.process_threshold_mib, settings.process_recovery_mib,
                settings.process_trigger_samples, settings.process_recovery_samples,
            ),
        }
        self._email_pending = asyncio.Event()
        self._llm_settings = llm_settings
        self._model_lock = model_lock
        self._cpu_sampler = cpu_sampler
        self._diagnosis = diagnosis or DiagnosisService(
            client, llm_settings, DiagnosisSettings(), store.diagnoses, cpu_sampler,
        )
        self._health_targets = self._diagnosis.settings.health_urls
        self._health_timeout = self._diagnosis.settings.tool_timeout_seconds
        self.latest_health: dict[str, HttpHealthSnapshot] = {}
        for target in self._health_targets:
            self._rules[f"http_health:{target}"] = AlertRule(
                threshold=1, recovery_threshold=1,
                trigger_samples=settings.health_trigger_samples,
                recovery_samples=settings.health_recovery_samples,
            )

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._watch_periodic("memory", collect_memory))
            tasks.create_task(self._watch_periodic("disk", lambda: collect_disk(self._disk_path)))
            tasks.create_task(self._watch_periodic("process", lambda: collect_top_memory_processes(limit=5)))
            tasks.create_task(self._watch_cpu())
            for target, url in self._health_targets.items():
                tasks.create_task(self._watch_http_health(target, str(url)))
            tasks.create_task(self._dispatch_emails())

    async def _watch_periodic(self, kind: str, collect: Callable[[], AlertSnapshot]) -> None:
        while True:
            await self.sample_once(kind, collect)
            await asyncio.sleep(self._settings.sample_interval_seconds)

    async def _watch_cpu(self) -> None:
        sequence = 0
        while True:
            next_sequence, snapshot = await self._cpu_sampler.next_sample(sequence)
            if next_sequence > sequence + 1:
                self._rules["cpu"].evaluate(None)
            sequence = next_sequence
            await self.record_sample("cpu", snapshot)

    async def _watch_http_health(self, target: str, url: str) -> None:
        kind = f"http_health:{target}"
        loop = asyncio.get_running_loop()
        while True:
            next_sample = loop.time() + self._settings.sample_interval_seconds
            snapshot = await probe_http_health(target, url, timeout_seconds=self._health_timeout)
            self.latest_health[target] = snapshot
            await self.record_sample(kind, snapshot)
            await asyncio.sleep(max(0, next_sample - loop.time()))

    async def sample_once(self, kind: str, collect: Callable[[], AlertSnapshot]) -> None:
        try:
            snapshot = await asyncio.to_thread(collect)
        except (OSError, psutil.Error, ValidationError) as exc:
            self._rules[kind].evaluate(None)
            logger.warning("%s alert sampling failed (%s)", kind, type(exc).__name__)
            return
        await self.record_sample(kind, snapshot)

    async def record_sample(self, kind: str, snapshot: AlertSnapshot) -> None:
        rule_key = self._disk_rule_key if kind == "disk" else kind
        rule = self._rules[kind]
        metric = METRICS[kind.partition(":")[0]]
        try:
            active_id = await asyncio.to_thread(self._store.active_alert_id, rule_key)
            rule.restore_active(active_id is not None)
            transition = rule.evaluate(_reading(snapshot))
            if transition == "triggered":
                if isinstance(snapshot, HttpHealthSnapshot):
                    summary = f"{snapshot.target} 健康检查连续 {rule.trigger_samples} 次失败"
                else:
                    summary = (
                        f"{metric.label}连续 {rule.trigger_samples} 次"
                        f"达到 {rule.threshold:g}{metric.unit}"
                    )
                await asyncio.to_thread(
                    self._store.open_alert,
                    rule_key, snapshot.collected_at, snapshot.model_dump_json(), summary,
                )
            elif transition == "recovered" and active_id is not None:
                if isinstance(snapshot, HttpHealthSnapshot):
                    summary = f"{snapshot.target} 健康检查连续 {rule.recovery_samples} 次成功"
                else:
                    summary = (
                        f"{metric.label}连续 {rule.recovery_samples} 次"
                        f"低于 {rule.recovery_threshold:g}{metric.unit}"
                    )
                await asyncio.to_thread(
                    self._store.recover_alert,
                    active_id, snapshot.collected_at, snapshot.model_dump_json(), summary,
                )
        except sqlite3.Error as exc:
            rule.evaluate(None)
            logger.warning("%s alert history unavailable (%s)", kind, exc)
        else:
            if transition is not None:
                self._email_pending.set()

    async def _dispatch_emails(self) -> None:
        while True:
            self._email_pending.clear()
            try:
                await self.deliver_pending()
            except sqlite3.Error as exc:
                logger.warning("Alert email history unavailable (%s)", exc)
                await asyncio.sleep(self._settings.sample_interval_seconds)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._email_pending.wait(), self._settings.sample_interval_seconds)

    async def deliver_pending(self) -> None:
        for email in await asyncio.to_thread(self._store.pending_emails):
            await self._deliver_email(email)

    async def _deliver_email(self, email: PendingAlertEmail) -> None:
        kind = email.rule_key.partition(":")[0]
        metric = METRICS[kind]
        snapshot = metric.snapshot_model.model_validate_json(email.metrics_json)
        body = f"{email.rule_summary}\n{_format_metrics(snapshot)}"
        label = f"{snapshot.target} {metric.label}" if isinstance(snapshot, HttpHealthSnapshot) else metric.label
        if email.transition == "triggered":
            condition = "失败" if isinstance(snapshot, HttpHealthSnapshot) else "过高"
            subject = f"运维告警 | {label}{condition}"
            if kind == "memory":
                body += f"\n\n{await self._process_evidence()}"
            diagnosis = await self._diagnosis_for_alert(email, metric, snapshot)
            body += f"\n\n自动诊断\n{diagnosis}"
            task_id = await asyncio.to_thread(self._store.diagnoses.for_alert, email.alert_id)
            if task_id is not None:
                body += f"\n诊断任务 ID：{task_id}"
        else:
            subject = f"运维恢复 | {label}已恢复"

        if await asyncio.to_thread(self._store.claim_email, email.alert_id, email.transition):
            sent = await send_alert_email(self._settings, subject, body)
            await asyncio.to_thread(self._store.finish_email, email.alert_id, email.transition, sent)

    async def _diagnosis_for_alert(
        self, email: PendingAlertEmail, metric: AlertMetric, snapshot: AlertSnapshot
    ) -> str:
        if email.diagnosis is not None:
            return email.diagnosis
        if not await asyncio.to_thread(self._store.claim_diagnosis, email.alert_id):
            # The report can commit before the alert's email text is saved.
            task_id = await asyncio.to_thread(self._store.diagnoses.for_alert, email.alert_id)
            if task_id is not None:
                task = await asyncio.to_thread(self._store.diagnoses.get, task_id)
                if task is not None and task.status == "succeeded" and task.answer is not None:
                    await asyncio.to_thread(self._store.save_diagnosis, email.alert_id, task.answer)
                    return task.answer
            return "上次自动诊断已启动，暂无可用结果。请查看本邮件中的采集数据。"

        diagnosis = await self._diagnose(email.alert_id, metric, snapshot)
        await asyncio.to_thread(self._store.save_diagnosis, email.alert_id, diagnosis)
        return diagnosis

    async def _process_evidence(self) -> str:
        try:
            snapshot = await asyncio.to_thread(collect_top_memory_processes, limit=5)
        except (OSError, psutil.Error, ValidationError) as exc:
            logger.warning("Alert process sampling failed (%s)", type(exc).__name__)
            return "进程数据暂时无法采集。"

        return _process_details(snapshot)

    async def _diagnose(self, alert_id: int, metric: AlertMetric, snapshot: AlertSnapshot) -> str:
        trigger = (
            f"目标别名 {snapshot.target}，探测结果 {snapshot.summary}。"
            if isinstance(snapshot, HttpHealthSnapshot) else f"触发读数 {_reading(snapshot)}{metric.unit}。"
        )
        request = ChatRequest(question=(
            f"后台触发{metric.label}告警。采集时间 {snapshot.collected_at.isoformat()}，"
            f"{trigger}"
            f"{metric.diagnosis_prompt}请简要说明采集到的证据、可能原因和后续检查建议。"
            "明确区分告警时的原始快照与后续采样。"
        ))
        try:
            reply = await self._diagnosis.run(
                uuid4(), request, source="alert", alert_id=alert_id,
                timeout_seconds=self._settings.diagnosis_timeout_seconds, lock=self._model_lock,
                health_alert=snapshot if isinstance(snapshot, HttpHealthSnapshot) else None,
            )
            return reply.answer
        except Exception as exc:
            logger.warning("Automatic diagnosis unavailable (%s)", type(exc).__name__)
            if not self._llm_settings.api_key.get_secret_value().strip():
                return "模型 API Key 未配置。"
            return "自动诊断暂时不可用，请查看本邮件中的采集数据。"
