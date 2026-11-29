import asyncio
import json

import httpx
import pytest
from langgraph.graph import END, START, StateGraph
from pydantic import SecretStr

from pythonproject9.agent.context import AgentContext
from pythonproject9.agent.graph import call_model
from pythonproject9.agent.loop import AgentError
from pythonproject9.agent.state import AgentState
from pythonproject9.config import LLMSettings
from pythonproject9.schemas.llm import TokenUsage
from pythonproject9.tools.registry import TOOL_DEFINITIONS


def initial_state(usage_complete=True):
    return AgentState(
        messages=[{"role": "user", "content": "Explain memory"}],
        model_calls=1,
        tool_calls_used=0,
        total_usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        usage_complete=usage_complete,
        last_response=None,
        reply=None,
    )


def model_graph():
    builder = StateGraph(AgentState, context_schema=AgentContext)
    builder.add_node("model", call_model)
    builder.add_edge(START, "model")
    builder.add_edge("model", END)
    return builder.compile()


@pytest.fixture
def settings():
    return LLMSettings(
        _env_file=None, base_url="https://model.example.test/v1",
        model="test-model", api_key=SecretStr("test-key"),
        timeout_seconds=5, max_output_tokens=128,
    )


@pytest.mark.parametrize("previous_complete, include_usage", [
    (True, True), (False, True), (True, False),
])
def test_model_node_through_graph(settings, previous_complete, include_usage):
    original = initial_state(previous_complete)
    calls = []

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)
        assert body["tools"] == TOOL_DEFINITIONS
        assert body["messages"] == original["messages"]
        payload = {"choices": [{
            "message": {"role": "assistant", "content": "Reply"},
            "finish_reason": "stop",
        }]}
        if include_usage:
            payload["usage"] = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
        return httpx.Response(200, json=payload)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            context = AgentContext(client=client, settings=settings)
            result = await model_graph().ainvoke(original, context=context)
        assert result["model_calls"] == 2
        assert result["tool_calls_used"] == 0
        assert result["messages"] == original["messages"]
        assert result["last_response"].choices[0].message.content == "Reply"
        assert result["usage_complete"] is (previous_complete and include_usage)
        assert result["total_usage"].total_tokens == (45 if include_usage else 15)
        assert result["reply"] is None
        assert original["model_calls"] == 1
        assert original["last_response"] is None
        assert original["total_usage"].total_tokens == 15

    asyncio.run(check())
    assert len(calls) == 1


def test_model_node_stops_before_request_at_limit(settings):
    def unexpected_request(request):
        pytest.fail("Reached limit must prevent any model request.")

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
            context = AgentContext(client=client, settings=settings, max_model_calls=1)
            with pytest.raises(AgentError, match="模型调用次数已达上限"):
                await model_graph().ainvoke(initial_state(), context=context)

    asyncio.run(check())
