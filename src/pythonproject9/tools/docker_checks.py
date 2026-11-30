import re
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field, ValidationError, field_validator

from pythonproject9.config import ComposeTarget, DiagnosisSettings, DockerName, DockerTarget
from pythonproject9.tools.diagnostic_output import log_excerpt, read_command
from pythonproject9.tools.executor import ToolExecutionError


_MAX_CONTAINERS = 3
_ID_PATTERN = r"^[0-9a-f]{64}$"
_COMPOSE_LIST_FORMAT = '{{if ne (.Label "com.docker.compose.oneoff") "True"}}{{.ID}}{{end}}'
_INSPECT_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},"status":{{json .State.Status}},'
    '"restarting":{{json .State.Restarting}},"restart_count":{{json .RestartCount}},'
    '"exit_code":{{json .State.ExitCode}},"oom_killed":{{json .State.OOMKilled}},'
    '"started_at":{{json .State.StartedAt}},"finished_at":{{json .State.FinishedAt}},'
    '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
    '{{with .Config.Labels}}'
    '"project":{{json (index . "com.docker.compose.project")}},'
    '"service":{{json (index . "com.docker.compose.service")}},'
    '"oneoff":{{json (index . "com.docker.compose.oneoff")}}'
    '{{else}}"project":null,"service":null,"oneoff":null{{end}}}'
)


class DockerState(BaseModel):
    id: str = Field(pattern=_ID_PATTERN, exclude=True)
    name: DockerName
    status: str
    restarting: bool
    restart_count: int
    exit_code: int
    oom_killed: bool
    started_at: datetime
    finished_at: datetime
    health: str | None
    project: str | None = Field(exclude=True)
    service: str | None = Field(exclude=True)
    oneoff: str | None = Field(exclude=True)

    @field_validator("name", mode="before")
    @classmethod
    def strip_container_name_prefix(cls, name: str) -> str:
        return name.removeprefix("/") if isinstance(name, str) else name


async def _compose_container_ids(target: ComposeTarget) -> tuple[list[str], bool]:
    code, output, truncated = await read_command(
        "docker", "container", "ls", "--all", "--no-trunc",
        "--filter", f"label=com.docker.compose.project={target.project}",
        "--filter", f"label=com.docker.compose.service={target.service}",
        "--format", _COMPOSE_LIST_FORMAT, byte_limit=4096,
    )
    if code != 0:
        raise ToolExecutionError("无法枚举配置的 Compose 服务容器。")
    ids = list(dict.fromkeys(line for line in output.splitlines() if re.fullmatch(_ID_PATTERN, line)))
    if not ids:
        raise ToolExecutionError("配置的 Compose 服务当前没有可读取的容器。")
    return ids[:_MAX_CONTAINERS], truncated or len(ids) > _MAX_CONTAINERS


async def _docker_states(target: DockerTarget) -> tuple[list[DockerState], bool]:
    if isinstance(target, ComposeTarget):
        identifiers, partial = await _compose_container_ids(target)
    else:
        identifiers, partial = [target], False

    code, output, truncated = await read_command(
        "docker", "container", "inspect", "--format", _INSPECT_FORMAT, "--", *identifiers, byte_limit=8192,
    )
    states = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            state = DockerState.model_validate_json(line)
        except ValidationError:
            continue
        if isinstance(target, ComposeTarget):
            if (
                state.id in identifiers and state.project == target.project
                and state.service == target.service and (state.oneoff or "").casefold() != "true"
            ):
                states.append(state)
        elif state.name == target:
            states.append(state)

    if not states:
        raise ToolExecutionError("无法读取指定容器状态。请检查容器是否存在以及 Agent 运行账户的 Docker 访问权限。")
    return states, partial or truncated or code != 0 or len(states) != len(identifiers)


async def docker_status(target: DockerTarget) -> dict:
    states, partial = await _docker_states(target)
    containers = [
        {"container_id": state.id[:12], **state.model_dump(mode="json")} for state in states
    ]
    return {"containers": containers, "partial": partial}


async def docker_logs(
    target: DockerTarget, settings: DiagnosisSettings, *, alert_time: datetime | None = None,
) -> dict:
    states, partial = await _docker_states(target)
    now = datetime.now(UTC)
    anchor = alert_time or now
    window = timedelta(seconds=settings.docker_log_window_seconds)
    since = (anchor - window).isoformat()
    until = min(now, anchor + window).isoformat()

    logs = []
    for state in states:
        container = {"container": state.name, "container_id": state.id[:12]}
        code, output, truncated = await read_command(
            "docker", "container", "logs", "--timestamps", "--since", since, "--until", until,
            "--tail", str(settings.log_lines), "--", state.id,
            byte_limit=65536 // len(states), include_stderr=True,
        )
        if code != 0:
            logs.append({**container, "error": "无法读取该容器的 Docker 日志。"})
            partial = True
            continue
        excerpt = log_excerpt(output, settings.log_max_chars // len(states), truncated, timestamped=True)
        logs.append({**container, **excerpt})
        partial |= excerpt["truncated"]

    if all("error" in result for result in logs):
        raise ToolExecutionError("无法读取指定容器的 Docker 日志。请检查日志驱动及 Agent 运行账户权限。")
    return {"since": since, "until": until, "containers": logs, "partial": partial}
