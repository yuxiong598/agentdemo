import asyncio
import math

import httpx

from pythonproject9.agent.context import AgentContext
from pythonproject9.agent.graph import build_graph
from pythonproject9.agent.loop import AGENT_SYSTEM_PROMPT, AgentError
from pythonproject9.agent.state import AgentState
from pythonproject9.config import LLMSettings
from pythonproject9.monitoring.sampler import CpuSampler
from pythonproject9.schemas.chat import ChatReply, ChatRequest
from pythonproject9.schemas.llm import TokenUsage

_graph = build_graph()


def build_initial_state(request: ChatRequest) -> AgentState:
    return AgentState(
        messages=[
            {"role": "system", "content": AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": request.question},
        ],
        model_calls=0,
        tool_calls_used=0,
        total_usage=TokenUsage(
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
        ),
        usage_complete=True,
        last_response=None,
        reply=None,
    )


async def run_graph_agent(
    client: httpx.AsyncClient,
    settings: LLMSettings,
    request: ChatRequest,
    *,
    max_model_calls: int = 10,
    max_tool_calls: int = 8,
    total_timeout_seconds: float = 120.0,
    cpu_sampler: CpuSampler | None = None,
) -> ChatReply:
    if not math.isfinite(total_timeout_seconds) or total_timeout_seconds <= 0:
        raise AgentError("任务总超时必须是大于 0 的有限数值。")
    if max_model_calls < 1 or max_tool_calls < 0:
        raise AgentError("模型调用上限必须至少为 1，工具调用上限不能为负数。")

    context = AgentContext(
        client=client,
        settings=settings,
        max_model_calls=max_model_calls,
        max_tool_calls=max_tool_calls,
        cpu_sampler=cpu_sampler,
    )

    try:
        async with asyncio.timeout(total_timeout_seconds):
            final_state = await _graph.ainvoke(
                build_initial_state(request),
                config={"recursion_limit": 2 * max_model_calls + 2},
                context=context,
            )
    except TimeoutError as exc:
        raise AgentError("Agent 任务总耗时超过限制。") from exc

    reply = final_state["reply"]
    if reply is None:
        raise AgentError("诊断图未生成最终回答。")
    return reply
