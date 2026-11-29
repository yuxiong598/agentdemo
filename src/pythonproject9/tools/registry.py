from pythonproject9.schemas.tools import (
    EmptyToolArguments,
    MemoryToolArguments,
    ProcessToolArguments,
)


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": argument_model.model_json_schema(),
        },
    }
    for name, description, argument_model in (
        (
            "get_memory",
            "查询运行本应用的机器的当前内存状态，返回总内存、可用内存、使用率和采集时间。",
            MemoryToolArguments,
        ),
        (
            "get_disk",
            "查询应用配置的磁盘分区，返回路径、总容量、已用和可用空间、使用率和采集时间。",
            EmptyToolArguments,
        ),
        (
            "get_cpu",
            "读取整机最近一个采样周期的平均 CPU 使用率、采样时长和采集时间。",
            EmptyToolArguments,
        ),
        (
            "get_top_memory_processes",
            "按常驻内存（RSS）从高到低查询进程，返回 PID、名称、RSS 字节数和采集时间。",
            ProcessToolArguments,
        ),
        (
            "get_system_info",
            "查询运行本应用的机器的系统环境，返回操作系统、发行版本、Linux 发行版（如可用）、"
            "硬件架构、逻辑 CPU 核数和采集时间。",
            EmptyToolArguments,
        ),
    )
]
