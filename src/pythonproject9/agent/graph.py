from typing import Any,Literal

from langgraph.runtime import Runtime
from langgraph.graph import END, START, StateGraph

from pythonproject9.agent.context import AgentContext
from pythonproject9.agent.loop import AgentError, execute_requested_tools
from pythonproject9.agent.state import AgentState
from pythonproject9.llm.client import request_chat_completion
from pythonproject9.schemas.llm import TokenUsage
from pythonproject9.schemas.chat import ChatReply
from pythonproject9.tools.registry import TOOL_DEFINITIONS


async def call_model(
    state: AgentState,
    runtime: Runtime[AgentContext],
) -> dict[str, Any]:
    context = runtime.context

    if state["model_calls"] >= context.max_model_calls:
        raise AgentError("模型调用次数已达上限。")

    result = await request_chat_completion(
        context.client,
        context.settings,
        state["messages"],
        tools=TOOL_DEFINITIONS,
    )

    total_usage = state["total_usage"]
    usage_complete = state["usage_complete"]

    if result.usage is None:
        usage_complete = False
    else:
        total_usage = TokenUsage(
            prompt_tokens=(
                total_usage.prompt_tokens
                + result.usage.prompt_tokens
            ),
            completion_tokens=(
                total_usage.completion_tokens
                + result.usage.completion_tokens
            ),
            total_tokens=(
                total_usage.total_tokens
                + result.usage.total_tokens
            ),
        )

    return {
        "model_calls": state["model_calls"] + 1,
        "last_response": result,
        "total_usage": total_usage,
        "usage_complete": usage_complete,
    }


async def execute_tools(
    state: AgentState,
    runtime: Runtime[AgentContext],
) -> dict[str, Any]:
    response = state["last_response"]
    if response is None:
        raise AgentError("缺少模型响应。")

    choice = response.choices[0]
    message = choice.message
    context = runtime.context

    if choice.finish_reason != "tool_calls":
        raise AgentError("工具调用响应未正常结束，停止执行。")

    if state["model_calls"] >= context.max_model_calls:
        raise AgentError("模型调用次数已达上限，停止执行工具。")

    sampler = context.cpu_sampler
    results = await execute_requested_tools(
        message,
        remaining_calls=(
            context.max_tool_calls - state["tool_calls_used"]
        ),
        cpu_snapshot=sampler.latest if sampler is not None else None,
    )

    messages = [
        *state["messages"],
        message.model_dump(mode="json", exclude_none=True),
        *results,
    ]

    return {
        "messages": messages,
        "tool_calls_used": state["tool_calls_used"] + len(results),
    }

def finish_answer(state: AgentState) -> dict[str, Any]:
    response = state["last_response"]
    if response is None:
        raise AgentError("缺少模型响应。")

    choice = response.choices[0]
    content = choice.message.content

    if content is None or not content.strip():
        raise AgentError("模型未返回可展示的回答。")

    return {
        "reply": ChatReply(
            answer=content.strip(),
            finish_reason=choice.finish_reason,
            usage=(
                state["total_usage"]
                if state["usage_complete"]
                else None
            ),
        )
    }


def route_after_model(
    state: AgentState,
) -> Literal["tools", "finish"]:
    response = state["last_response"]
    if response is None:
        raise AgentError("缺少模型响应。")

    if response.choices[0].message.tool_calls:
        return "tools"

    return "finish"

def build_graph():
    builder = StateGraph(
        AgentState,
        context_schema=AgentContext,
    )

    builder.add_node("model", call_model)
    builder.add_node("tools", execute_tools)
    builder.add_node("finish", finish_answer)

    builder.add_edge(START, "model")

    builder.add_conditional_edges(
        "model",
        route_after_model,
        {
            "tools": "tools",
            "finish": "finish",
        },
    )

    builder.add_edge("tools", "model")
    builder.add_edge("finish", END)

    return builder.compile()
