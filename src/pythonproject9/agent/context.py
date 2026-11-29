from dataclasses import dataclass

import httpx

from pythonproject9.config import LLMSettings
from pythonproject9.monitoring.sampler import CpuSampler


@dataclass
class AgentContext:
    client: httpx.AsyncClient
    settings: LLMSettings
    max_model_calls: int = 10
    max_tool_calls: int = 8
    cpu_sampler: CpuSampler | None = None
