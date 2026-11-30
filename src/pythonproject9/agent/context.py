from dataclasses import dataclass, field

import httpx

from pythonproject9.agent.audit import DiagnosisAudit
from pythonproject9.config import DiagnosisSettings, LLMSettings
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.monitoring import HttpHealthSnapshot
from pythonproject9.tools.registry import TOOL_DEFINITIONS
from pythonproject9.tools.service_checks import service_tool_definitions


@dataclass
class AgentContext:
    client: httpx.AsyncClient
    settings: LLMSettings
    max_model_calls: int = 10
    max_tool_calls: int = 8
    cpu_sampler: CpuSampler | None = None
    diagnosis_settings: DiagnosisSettings | None = None
    audit: DiagnosisAudit | None = None
    health_alert: HttpHealthSnapshot | None = None
    tokens_charged: int = field(init=False, default=0)
    tools: list[dict] = field(init=False)

    def __post_init__(self) -> None:
        self.tools = list(TOOL_DEFINITIONS)
        if self.diagnosis_settings is not None:
            self.tools.extend(service_tool_definitions(self.diagnosis_settings))
