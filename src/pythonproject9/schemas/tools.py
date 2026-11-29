from pydantic import BaseModel, ConfigDict, Field


class EmptyToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MemoryToolArguments(EmptyToolArguments):
    pass


class ProcessToolArguments(EmptyToolArguments):
    limit: int = Field(
        default=10, strict=True, ge=1, le=50, description="最多返回的进程数"
    )
