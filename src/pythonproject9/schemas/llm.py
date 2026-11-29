from typing import Literal

from pydantic import BaseModel, Field


class TokenUsage(BaseModel):
    prompt_tokens: int = Field(ge=0, strict=True)
    completion_tokens: int = Field(ge=0, strict=True)
    total_tokens: int = Field(ge=0, strict=True)

class FunctionCall(BaseModel):
    name: str = Field(min_length=1)
    arguments: str


class ToolCall(BaseModel):
    id: str = Field(min_length=1)
    type: Literal["function"]
    function: FunctionCall

class AssistantMessage(BaseModel):
    role: Literal["assistant"]
    content: str | None = None
    tool_calls: list[ToolCall] | None = None


class CompletionChoice(BaseModel):
    message: AssistantMessage
    finish_reason: str = Field(min_length=1)


class ChatCompletionResponse(BaseModel):
    choices: list[CompletionChoice] = Field(min_length=1)
    usage: TokenUsage | None = None

