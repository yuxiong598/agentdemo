import asyncio
import json
from time import perf_counter
from typing import Any, Literal

from langgraph.runtime import Runtime
from langgraph.graph import END, START, StateGraph

from pythonproject9.agent.context import AgentContext
from pythonproject9.agent.loop import AgentError, execute_requested_tools
from pythonproject9.agent.state import AgentState
from pythonproject9.llm.client import LLMTimeoutError, request_chat_completion
from pythonproject9.schemas.llm import TokenUsage
from pythonproject9.schemas.chat import ChatReply


async def call_model(
    state: AgentState,
    runtime: Runtime[AgentContext],
) -> dict[str, Any]:
    context = runtime.context

    if state["model_calls"] >= context.max_model_calls:
        raise AgentError("模型调用次数已达上限。")

    settings = context.settings
    policy = context.diagnosis_settings
    estimated_input = 0
    if policy is not None:
        # Provider tokenizers and message templates vary. Reserve from the
        # serialized request, then reconcile with the provider's usage.
        serialized = json.dumps(
            {"messages": state["messages"], "tools": context.tools},
            ensure_ascii=False, separators=(",", ":"),
        )
        estimated_input = len(serialized.encode("utf-8")) + 64
        remaining = policy.token_budget - context.tokens_charged - estimated_input
        if remaining <= 0:
            raise AgentError("任务剩余 Token 预算不足，未发起下一轮模型调用。")
        if remaining < settings.max_output_tokens:
            settings = settings.model_copy(update={"max_output_tokens": remaining})

    audit = context.audit
    round_number = state["model_calls"] + 1
    if audit is not None:
        await audit.record("model_started", {"round": round_number})
    started = perf_counter()
    try:
        result = await request_chat_completion(
            context.client, settings, state["messages"], tools=context.tools,
        )
    except (asyncio.CancelledError, Exception) as exc:
        if audit is not None:
            audit.usage = None
            status = "failed"
            if isinstance(exc, asyncio.CancelledError):
                status = "cancelled"
            elif isinstance(exc, LLMTimeoutError):
                status = "timed_out"
            await audit.record("model_finished", {
                "round": round_number, "usage": None,
                "status": status,
                "elapsed_ms": round((perf_counter() - started) * 1000),
            })
        raise
    elapsed_ms = round((perf_counter() - started) * 1000)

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

    if policy is not None:
        charge = estimated_input + settings.max_output_tokens if result.usage is None else result.usage.total_tokens
        context.tokens_charged += charge
    if audit is not None:
        audit.usage = total_usage if usage_complete else None
        await audit.record("model_finished", {
            "round": round_number, "status": "succeeded", "elapsed_ms": elapsed_ms,
            "usage": result.usage.model_dump() if result.usage is not None else None,
            "budget_charged_tokens": context.tokens_charged,
        })
    if policy is not None and context.tokens_charged > policy.token_budget:
        raise AgentError("模型报告的用量超过任务 Token 预算，诊断已停止。")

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
    policy = context.diagnosis_settings
    if policy is not None and context.tokens_charged >= policy.token_budget:
        raise AgentError("任务 Token 预算已用尽，停止执行工具。")

    sampler = context.cpu_sampler
    results = await execute_requested_tools(
        message,
        remaining_calls=(
            context.max_tool_calls - state["tool_calls_used"]
        ),
        cpu_snapshot=sampler.latest if sampler is not None else None,
        diagnosis_settings=context.diagnosis_settings,
        audit=context.audit,
        health_alert=context.health_alert,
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
