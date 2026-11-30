import os
from email.errors import HeaderParseError
from email.headerregistry import Address
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pythonproject9.schemas.tools import ToolTarget

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DISK_PATH =  Path(os.environ.get("OPSAGENT_DISK_PATH", Path.home().anchor))

CPU_SAMPLE_INTERVAL_SECONDS = float(
    os.environ.get("OPSAGENT_CPU_SAMPLE_INTERVAL_SECONDS", "60")
)

class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LLM_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    base_url: HttpUrl = "https://api.deepseek.com"
    model: str = Field(default="deepseek-flash", min_length=1)
    api_key: SecretStr = SecretStr("")
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    max_output_tokens: int = Field(default=512, ge=1, le=2048)


type ServiceUnit = Annotated[
    str, Field(max_length=200, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service$")
]

type DockerName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]


class ComposeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")]
    service: DockerName


type DockerTarget = DockerName | ComposeTarget


class DiagnosisSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OPSAGENT_DIAGNOSIS_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        hide_input_in_errors=True,
        extra="ignore",
    )

    services: dict[ToolTarget, ServiceUnit] = Field(default_factory=dict, max_length=30)
    health_urls: dict[ToolTarget, HttpUrl] = Field(default_factory=dict, max_length=30)
    journal_units: dict[ToolTarget, ServiceUnit] = Field(default_factory=dict, max_length=30)
    docker_targets: dict[ToolTarget, DockerTarget] = Field(default_factory=dict, max_length=30)
    docker_log_window_seconds: int = Field(default=300, ge=30, le=3600)
    tool_timeout_seconds: float = Field(default=5, gt=0, le=30)
    log_lines: int = Field(default=30, ge=1, le=100)
    log_max_chars: int = Field(default=3000, ge=100, le=10000)
    token_budget: int = Field(default=65536, ge=1, le=1000000)

    @field_validator("health_urls")
    @classmethod
    def reject_url_credentials(cls, urls: dict[str, HttpUrl]) -> dict[str, HttpUrl]:
        if any(url.username or url.password for url in urls.values()):
            raise ValueError("健康检查 URL 不得包含登录凭据。")
        return urls


class KnowledgeSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OPSAGENT_KNOWLEDGE_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
        extra="ignore",
    )

    enabled: bool = True
    directory: Path = Path(__file__).with_name("knowledge") / "docs"
    semantic_enabled: bool = True
    bge_cache_dir: Path | None = None
    max_results: int = Field(default=3, ge=1, le=6)

    @field_validator("directory")
    @classmethod
    def resolve_directory(cls, path: Path) -> Path:
        return PROJECT_ROOT / path

    @field_validator("bge_cache_dir")
    @classmethod
    def resolve_bge_cache_dir(cls, path: Path | None) -> Path | None:
        return PROJECT_ROOT / path if path is not None else None


class AlertSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OPSAGENT_ALERT_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
        extra="ignore",
    )

    enabled: bool = False
    sample_interval_seconds: float = Field(default=60, ge=1, allow_inf_nan=False)
    memory_threshold_percent: float = Field(default=90, gt=0, le=100)
    memory_trigger_samples: int = Field(default=3, ge=1)
    memory_recovery_percent: float = Field(default=85, gt=0, le=100)
    memory_recovery_samples: int = Field(default=2, ge=1)
    disk_threshold_percent: float = Field(default=90, gt=0, le=100)
    disk_trigger_samples: int = Field(default=3, ge=1)
    disk_recovery_percent: float = Field(default=85, gt=0, le=100)
    disk_recovery_samples: int = Field(default=2, ge=1)
    cpu_threshold_percent: float = Field(default=90, gt=0, le=100)
    cpu_trigger_samples: int = Field(default=3, ge=1)
    cpu_recovery_percent: float = Field(default=85, gt=0, le=100)
    cpu_recovery_samples: int = Field(default=2, ge=1)
    process_threshold_mib: float = Field(default=2048, gt=0, allow_inf_nan=False)
    process_trigger_samples: int = Field(default=3, ge=1)
    process_recovery_mib: float = Field(default=1536, gt=0, allow_inf_nan=False)
    process_recovery_samples: int = Field(default=2, ge=1)
    health_trigger_samples: int = Field(default=3, ge=1)
    health_recovery_samples: int = Field(default=2, ge=1)
    diagnosis_timeout_seconds: float = Field(default=20, gt=0, le=120)
    db_path: Path = PROJECT_ROOT / "data" / "alerts.sqlite3"
    smtp_host: str = ""
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_security: Literal["ssl", "starttls"] = "ssl"
    smtp_timeout_seconds: float = Field(default=10, gt=0, le=60)
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    email_from: str = ""
    email_to: str = ""

    @field_validator("db_path")
    @classmethod
    def resolve_db_path(cls, path: Path) -> Path:
        return PROJECT_ROOT / path

    @model_validator(mode="after")
    def validate_alert_configuration(self) -> Self:
        for label, recovery, trigger in (
            ("内存", self.memory_recovery_percent, self.memory_threshold_percent),
            ("磁盘", self.disk_recovery_percent, self.disk_threshold_percent),
            ("CPU", self.cpu_recovery_percent, self.cpu_threshold_percent),
            ("进程内存", self.process_recovery_mib, self.process_threshold_mib),
        ):
            if recovery >= trigger:
                raise ValueError(f"{label}恢复阈值必须低于告警阈值。")
        if not self.enabled:
            return self

        if not self.smtp_host:
            raise ValueError("启用邮件告警时必须配置 SMTP 主机。")
        if bool(self.smtp_username) != bool(self.smtp_password.get_secret_value()):
            raise ValueError("SMTP 用户名和密码需同时配置。")
        for address in (self.email_from, self.email_to):
            try:
                parsed = Address(addr_spec=address)
            except (HeaderParseError, ValueError, IndexError):
                raise ValueError("发件地址和收件地址必须各为一个邮箱地址。") from None
            if not parsed.username or not parsed.domain:
                raise ValueError("发件地址和收件地址必须各为一个邮箱地址。")
        return self
