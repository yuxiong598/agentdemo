from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


type ToolTarget = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]


class EmptyToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MemoryToolArguments(EmptyToolArguments):
    pass


class ProcessToolArguments(EmptyToolArguments):
    limit: int = Field(
        default=10, strict=True, ge=1, le=50, description="最多返回的进程数"
    )


class TargetToolArguments(EmptyToolArguments):
    target: ToolTarget
