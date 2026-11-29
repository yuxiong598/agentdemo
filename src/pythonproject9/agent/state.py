from typing import Any, TypedDict

from pythonproject9.schemas.chat import ChatReply
from pythonproject9.schemas.llm import (
    ChatCompletionResponse,
    TokenUsage,
)


class AgentState(TypedDict):
    messages: list[dict[str, Any]]
    model_calls: int
    tool_calls_used: int
    total_usage: TokenUsage
    usage_complete: bool
    last_response: ChatCompletionResponse | None
    reply: ChatReply | None