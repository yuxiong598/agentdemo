import json
from datetime import UTC, datetime

from pythonproject9.config import DiagnosisSettings
from pythonproject9.monitoring.health import probe_http_health
from pythonproject9.schemas.monitoring import HttpHealthSnapshot
from pythonproject9.schemas.tools import TargetToolArguments
from pythonproject9.tools.diagnostic_output import log_excerpt, read_command
from pythonproject9.tools.docker_checks import docker_logs, docker_status
from pythonproject9.tools.executor import ToolExecutionError, parse_tool_arguments


SERVICE_TOOLS = {
    "get_service_status": ("services", "查询预设 systemd 服务的加载、运行和退出状态。"),
    "check_http_health": ("health_urls", "对预设健康端点执行 GET，返回状态码。"),
    "get_service_logs": ("journal_units", "查询预设服务最近的 journal 日志，返回脱敏片段。"),
    "get_docker_status": ("docker_targets", "查询预设 Docker 容器或 Compose 服务的运行、重启及退出状态。"),
    "get_docker_logs": ("docker_targets", "查询预设 Docker 容器或 Compose 服务故障时段附近的脱敏日志。"),
}

_UNIT_PROPERTIES = (
    "LoadState", "ActiveState", "SubState", "Result", "ExecMainStatus", "MainPID",
)


def service_tool_definitions(settings: DiagnosisSettings) -> list[dict]:
    definitions = []
    for name, (field, description) in SERVICE_TOOLS.items():
        targets = getattr(settings, field)
        if targets:
            schema = TargetToolArguments.model_json_schema()
            schema["properties"]["target"]["enum"] = sorted(targets)
            definitions.append({
                "type": "function",
                "function": {"name": name, "description": description, "parameters": schema},
            })
    return definitions


async def execute_service_tool(
    name: str, arguments: str, settings: DiagnosisSettings, *, health_alert: HttpHealthSnapshot | None = None,
) -> str:
    field, _ = SERVICE_TOOLS[name]
    targets = getattr(settings, field)
    params = parse_tool_arguments(TargetToolArguments, arguments, "服务诊断")
    if params.target not in targets:
        raise ToolExecutionError("目标未在该工具的允许列表中。")

    target = targets[params.target]
    if name == "check_http_health":
        snapshot = await probe_http_health(params.target, str(target))
        if snapshot.error is not None:
            raise ToolExecutionError(f"{snapshot.summary}。")
        return json.dumps({
            **snapshot.model_dump(mode="json", exclude_none=True), "healthy": snapshot.healthy,
        }, ensure_ascii=False)
    if name == "get_docker_status":
        result = await docker_status(target)
    elif name == "get_docker_logs":
        alert_time = (
            health_alert.collected_at
            if health_alert is not None and health_alert.target == params.target else None
        )
        result = await docker_logs(target, settings, alert_time=alert_time)
    elif name == "get_service_status":
        code, output, truncated = await read_command(
            "systemctl", "show", "--no-pager", "--property=" + ",".join(_UNIT_PROPERTIES),
            "--", str(target), byte_limit=4096,
        )
        if code != 0 or truncated:
            raise ToolExecutionError("无法读取配置服务的 systemd 状态。")
        result = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        result = {key: result[key] for key in _UNIT_PROPERTIES if key in result}
        if not result:
            raise ToolExecutionError("systemd 未返回服务状态。")
    else:
        code, output, truncated = await read_command(
            "journalctl", "--quiet", "--no-pager", "--output=cat",
            f"--lines={settings.log_lines}", "--unit", str(target), byte_limit=65536,
        )
        if code != 0:
            raise ToolExecutionError("无法读取配置服务的 journal 日志。")
        result = log_excerpt(output, settings.log_max_chars, truncated)

    return json.dumps({
        "target": params.target,
        "collected_at": datetime.now(UTC).isoformat(),
        **result,
    }, ensure_ascii=False)
