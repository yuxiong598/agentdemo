import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from pythonproject9.agent import loop
from pythonproject9.config import LLMSettings
from pythonproject9.schemas.chat import ChatRequest
from pythonproject9.schemas.llm import AssistantMessage


@pytest.fixture
def settings():
    return LLMSettings(
        _env_file=None, base_url="https://model.example.test/v1",
        model="test-model", api_key=SecretStr("test-key"),
        timeout_seconds=5, max_output_tokens=128,
    )


def tool_message(arguments="{}", call_id="memory_001"):
    return {
        "role": "assistant", "content": None,
        "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": "get_memory", "arguments": arguments},
        }],
    }


def completion(message, reason, usage=True):
    result = {"choices": [{"message": message, "finish_reason": reason}]}
    if usage:
        result["usage"] = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
    return result


def test_agent_direct_answer(settings):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=completion(
            {"role": "assistant", "content": "  Direct answer  "}, "stop"
        ))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await loop.run_agent(client, settings, ChatRequest(question="Explain memory"))
        assert result.answer == "Direct answer"
        assert result.usage.total_tokens == 30
        assert result.finish_reason == "stop"

    asyncio.run(check())
    assert len(calls) == 1


@pytest.mark.parametrize("complete_usage", [True, False])
def test_agent_tool_round_trip(settings, monkeypatch, complete_usage):
    requests = []
    executions = []
    evidence = {"used_percentage": 50.0}

    def execute_tool(name, arguments, *, cpu_snapshot=None):
        executions.append((name, arguments))
        return json.dumps(evidence)

    monkeypatch.setattr(loop, "execute_tool", execute_tool)

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["tools"] == loop.TOOL_DEFINITIONS
        if len(requests) == 1:
            assert len(body["messages"]) == 2
            return httpx.Response(200, json=completion(tool_message(), "tool_calls", complete_usage))
        assert len(body["messages"]) == 4
        assert body["messages"][2]["tool_calls"] == tool_message()["tool_calls"]
        result_message = body["messages"][3]
        assert result_message["role"] == "tool"
        assert result_message["tool_call_id"] == "memory_001"
        assert json.loads(result_message["content"]) == evidence
        return httpx.Response(200, json=completion(
            {"role": "assistant", "content": "Memory usage is 50%."}, "stop"
        ))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await loop.run_agent(client, settings, ChatRequest(question="Check memory"))
        assert result.answer == "Memory usage is 50%."
        if complete_usage:
            assert result.usage.model_dump() == {
                "prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60,
            }
        else:
            assert result.usage is None

    asyncio.run(check())
    assert len(requests) == 2
    assert executions == [("get_memory", "{}")]


@pytest.mark.parametrize("max_model_calls, max_tool_calls, expected_requests, expected_executions", [
    (1, 8, 1, 0),
    (2, 8, 2, 1),
    (3, 0, 1, 0),
    (3, 1, 2, 1),
])
def test_agent_stops_at_limits(settings, monkeypatch, max_model_calls, max_tool_calls,
                              expected_requests, expected_executions):
    requests = []
    executions = []

    def execute_tool(name, arguments, *, cpu_snapshot=None):
        executions.append(name)
        return "{}"

    monkeypatch.setattr(loop, "execute_tool", execute_tool)

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=completion(
            tool_message(call_id=f"call_{len(requests)}"), "tool_calls"
        ))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(loop.AgentError):
                await loop.run_agent(
                    client, settings, ChatRequest(question="Check memory"),
                    max_model_calls=max_model_calls, max_tool_calls=max_tool_calls,
                )

    asyncio.run(check())
    assert len(requests) == expected_requests
    assert len(executions) == expected_executions


@pytest.mark.parametrize("content", [None, "   "])
def test_agent_rejects_empty_final_answer(settings, content):
    def handler(request):
        return httpx.Response(200, json=completion(
            {"role": "assistant", "content": content}, "stop"
        ))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(loop.AgentError, match="模型未返回工具调用或可展示的回答"):
                await loop.run_agent(client, settings, ChatRequest(question="Test"))

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["duplicate_id", "over_budget"])
def test_tool_batch_rejected_before_any_execution(monkeypatch, failure):
    message = tool_message()
    second = tool_message(call_id="memory_002")["tool_calls"][0]
    message["tool_calls"].append(second)
    if failure == "duplicate_id":
        second["id"] = "memory_001"

    def unexpected_execution(name, arguments, *, cpu_snapshot=None):
        pytest.fail("Rejected batches must not execute any tool.")

    monkeypatch.setattr(loop, "execute_tool", unexpected_execution)
    remaining = 2 if failure == "duplicate_id" else 1
    with pytest.raises(loop.AgentError):
        asyncio.run(loop.execute_requested_tools(AssistantMessage.model_validate(message), remaining))


def test_tool_error_is_returned_to_model():
    message = AssistantMessage.model_validate(tool_message(arguments='{"extra": true}'))
    results = asyncio.run(loop.execute_requested_tools(message, remaining_calls=1))
    assert len(results) == 1
    assert results[0]["tool_call_id"] == "memory_001"
    assert json.loads(results[0]["content"]) == {"error": "内存查询工具参数不合法。"}


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), float("-inf")])
def test_agent_rejects_invalid_total_timeout(settings, timeout):
    def unexpected_request(request):
        pytest.fail("Invalid timeout must be rejected before requesting the model.")

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
            with pytest.raises(loop.AgentError, match="任务总超时必须是大于 0 的有限数值"):
                await loop.run_agent(
                    client, settings, ChatRequest(question="Test"), total_timeout_seconds=timeout,
                )

    asyncio.run(check())


def test_agent_total_timeout_cancels_request(settings):
    cancelled = []

    async def handler(request):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(loop.AgentError, match="Agent 任务总耗时超过限制") as caught:
                await loop.run_agent(
                    client, settings, ChatRequest(question="Test"), total_timeout_seconds=0.1,
                )
            assert isinstance(caught.value.__cause__, TimeoutError)
            assert cancelled == [True]
            assert not client.is_closed
        assert client.is_closed

    asyncio.run(check())


def test_agent_total_timeout_covers_multiple_rounds(settings, monkeypatch):
    calls = []
    cancelled = []
    monkeypatch.setattr(loop, "execute_tool", lambda name, arguments, **kwargs: "{}")

    async def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json=completion(tool_message(), "tool_calls"))
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(loop.AgentError, match="Agent 任务总耗时超过限制"):
                await loop.run_agent(
                    client, settings, ChatRequest(question="Check memory"), total_timeout_seconds=0.1,
                )
        assert client.is_closed
        assert len(calls) == 2
        assert cancelled == [True]

    asyncio.run(check())


def test_agent_preserves_external_cancellation(settings):
    async def check():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def handler(request):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = asyncio.create_task(loop.run_agent(
                client, settings, ChatRequest(question="Test"), total_timeout_seconds=5,
            ))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert cancelled.is_set()
                assert task.cancelled()
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        assert client.is_closed

    asyncio.run(check())

