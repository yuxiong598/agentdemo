import asyncio
import json

import httpx
import pytest

from pythonproject9.llm.client import LLMRequestError
from pydantic import SecretStr

from pythonproject9.config import LLMSettings
from pythonproject9.llm.client import request_chat_completion


def test_chat_completion_success():
    settings = LLMSettings(
        _env_file=None,
        base_url="https://model.example.test/v1",
        model="test-model",
        api_key=SecretStr("test-key"),
        timeout_seconds=5,
        max_output_tokens=128,
    )

    messages = [
        {"role": "system", "content": "你是运维助手。"},
        {"role": "user", "content": "CPU 使用率是什么意思？"},
    ]

    expected = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "CPU 使用率表示采样期间的忙碌程度。",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
        },
    }

    requests = []

    def handle_request(request):
        requests.append(request)

        assert request.method == "POST"
        assert str(request.url) == (
            "https://model.example.test/v1/chat/completions"
        )
        assert request.headers["Authorization"] == "Bearer test-key"

        body = json.loads(request.content)
        assert body == {
            "model": "test-model",
            "messages": messages,
            "max_tokens": 128,
            "stream": False,
        }

        return httpx.Response(200, json=expected)

    async def check_request():
        transport = httpx.MockTransport(handle_request)

        async with httpx.AsyncClient(transport=transport) as client:
            result = await request_chat_completion(
                client,
                settings,
                messages,
            )

        assert result.model_dump(mode="json", exclude_unset=True) == expected
        assert result.choices[0].message.content == (
            "CPU 使用率表示采样期间的忙碌程度。"
        )
        assert result.usage is not None
        assert result.usage.total_tokens == 30

    asyncio.run(check_request())

    assert len(requests) == 1

@pytest.fixture
def llm_settings():
    return LLMSettings(
        _env_file=None,
        base_url="https://model.example.test/v1",
        model="test-model",
        api_key=SecretStr("test-key"),
        timeout_seconds=5,
        max_output_tokens=128,
    )

@pytest.mark.parametrize(
    "response, expected_message",
    [
        (
            httpx.Response(401),
            "模型服务返回 HTTP 401。",
        ),
        (
            httpx.Response(429),
            "模型服务返回 HTTP 429。",
        ),
        (
            httpx.Response(500),
            "模型服务返回 HTTP 500。",
        ),
        (
            httpx.Response(200, text="invalid json"),
            "模型服务返回了无效的 JSON。",
        ),
        (
            httpx.Response(200, json=[]),
            "模型服务返回的 JSON 必须是对象。",
        ),
        (
                httpx.Response(200, json={"choices": []}),
                "模型服务返回的数据结构不完整或不合法。",
        ),
    ],
)
def test_chat_completion_bad_response(
    llm_settings,
    response,
    expected_message,
):
    def handle_request(request):
        return response

    async def check_request():
        transport = httpx.MockTransport(handle_request)

        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(LLMRequestError) as caught:
                await request_chat_completion(
                    client,
                    llm_settings,
                    [{"role": "user", "content": "测试问题"}],
                )

        assert str(caught.value) == expected_message

    asyncio.run(check_request())


@pytest.mark.parametrize(
    "error_type, expected_message",
    [
        (httpx.ReadTimeout, "模型请求超时。"),
        (httpx.ConnectError, "暂时无法连接模型服务。"),
    ],
)
def test_chat_completion_network_error(
    llm_settings,
    error_type,
    expected_message,
):
    def handle_request(request):
        raise error_type("模拟网络故障", request=request)

    async def check_request():
        transport = httpx.MockTransport(handle_request)

        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(LLMRequestError) as caught:
                await request_chat_completion(
                    client,
                    llm_settings,
                    [{"role": "user", "content": "测试问题"}],
                )

        assert str(caught.value) == expected_message

    asyncio.run(check_request())


@pytest.mark.parametrize("tools", [None, [], "registered"])
def test_chat_completion_optional_tools(llm_settings, tools):
    from pythonproject9.tools.registry import TOOL_DEFINITIONS

    definitions = TOOL_DEFINITIONS if tools == "registered" else tools
    calls = []
    messages = [{"role": "user", "content": "Inspect memory"}]

    def handle_request(request):
        calls.append(request)
        body = json.loads(request.content)
        assert body["messages"] == messages
        assert body["model"] == llm_settings.model
        assert body["max_tokens"] == llm_settings.max_output_tokens
        assert body["stream"] is False
        if definitions:
            assert body["tools"] == definitions
            assert body["tool_choice"] == "auto"
        else:
            assert "tools" not in body
            assert "tool_choice" not in body
        return httpx.Response(200, json={
            "choices": [{
                "message": {"role": "assistant", "content": "Ready"},
                "finish_reason": "stop",
            }],
        })

    async def check_request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle_request)) as client:
            result = await request_chat_completion(
                client, llm_settings, messages, tools=definitions
            )
        assert result.choices[0].message.content == "Ready"

    asyncio.run(check_request())
    assert len(calls) == 1


def test_chat_completion_parses_tool_request(llm_settings):
    from pythonproject9.tools.registry import TOOL_DEFINITIONS

    expected_tool = {
        "id": "call_memory_001",
        "type": "function",
        "function": {"name": "get_memory", "arguments": "{}"},
    }
    calls = []

    def handle_request(request):
        calls.append(request)
        assert json.loads(request.content)["tools"] == TOOL_DEFINITIONS
        return httpx.Response(200, json={
            "choices": [{
                "message": {"role": "assistant", "content": None, "tool_calls": [expected_tool]},
                "finish_reason": "tool_calls",
            }],
        })

    async def check_request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle_request)) as client:
            result = await request_chat_completion(
                client, llm_settings,
                [{"role": "user", "content": "Inspect memory"}],
                tools=TOOL_DEFINITIONS,
            )
        choice = result.choices[0]
        assert choice.finish_reason == "tool_calls"
        assert choice.message.content is None
        assert choice.message.tool_calls[0].model_dump() == expected_tool

    asyncio.run(check_request())
    assert len(calls) == 1

