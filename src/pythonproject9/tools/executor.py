import psutil
from pydantic import BaseModel, ValidationError

from pythonproject9.config import DISK_PATH
from pythonproject9.monitoring.collector import (
    collect_disk,
    collect_memory,
    collect_system_info,
    collect_top_memory_processes,
)
from pythonproject9.schemas.monitoring import CpuSnapshot
from pythonproject9.schemas.tools import (
    EmptyToolArguments,
    MemoryToolArguments,
    ProcessToolArguments,
)


class ToolExecutionError(Exception):
    """工具调用无效或无法取得采集结果。"""


def parse_tool_arguments[Arguments: BaseModel](
    model: type[Arguments], arguments: str, tool_label: str
) -> Arguments:
    if len(arguments) > 2048:
        raise ToolExecutionError("工具参数过长。")
    try:
        return model.model_validate_json(arguments)
    except ValidationError as exc:
        raise ToolExecutionError(f"{tool_label}工具参数不合法。") from exc


def execute_tool(
    name: str, arguments: str, *, cpu_snapshot: CpuSnapshot | None = None
) -> str:
    try:
        match name:
            case "get_memory":
                parse_tool_arguments(MemoryToolArguments, arguments, "内存查询")
                return collect_memory().model_dump_json()
            case "get_disk":
                parse_tool_arguments(EmptyToolArguments, arguments, "磁盘查询")
                return collect_disk(DISK_PATH).model_dump_json()
            case "get_cpu":
                parse_tool_arguments(EmptyToolArguments, arguments, "CPU 查询")
                if cpu_snapshot is None:
                    raise ToolExecutionError("当前无可用 CPU 采样，请稍后重试。")
                return cpu_snapshot.model_dump_json()
            case "get_top_memory_processes":
                params = parse_tool_arguments(ProcessToolArguments, arguments, "进程查询")
                return collect_top_memory_processes(limit=params.limit).model_dump_json()
            case "get_system_info":
                parse_tool_arguments(EmptyToolArguments, arguments, "系统环境查询")
                return collect_system_info().model_dump_json()
            case _:
                raise ToolExecutionError("不支持的工具名称。")
    except (OSError, psutil.Error) as exc:
        raise ToolExecutionError("暂时无法采集该工具所需的系统信息。") from exc
