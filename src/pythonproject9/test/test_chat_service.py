import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from pythonproject9.config import LLMSettings
from pythonproject9.llm.client import LLMRequestError
from pythonproject9.schemas.chat import ChatRequest
from pythonproject9.service.chat import SYSTEM_PROMPT, answer_question


@pytest.fixture
def chat_settings():
    return LLMSettings(
        _env_file=None,
        base_url="https://model.example.test/v1",
        model="test-model",
        api_key=SecretStr("test-key"),
        timeout_seconds=5,
        max_output_tokens=128,
    )


@pytest.mark.parametrize(
    "finish_reason, usage",
    [
        ("stop", {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}),
        ("length", None),
    ],
)
def test_answer_question(chat_settings, finish_reason, usage):
    calls = []

    def handle_request(request):
        calls.append(request)
        body = json.loads(request.content)
        assert body["messages"] == [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Explain CPU usage"},
        ]
        return httpx.Response(200, json={
            "choices": [{
                "message": {"role": "assistant", "content": "  Evidence-based reply  "},
                "finish_reason": finish_reason,
            }],
            "usage": usage,
        })

    async def check_request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle_request)) as client:
            reply = await answer_question(
                client, chat_settings, ChatRequest(question="  Explain CPU usage  ")
            )
        assert reply.answer == "Evidence-based reply"
        assert reply.finish_reason == finish_reason
        if usage is None:
            assert reply.usage is None
        else:
            assert reply.usage.model_dump() == usage

    asyncio.run(check_request())
    assert len(calls) == 1


@pytest.mark.parametrize("content", [None, "", "   "])
def test_answer_question_rejects_empty_content(chat_settings, content):
    def handle_request(request):
        return httpx.Response(200, json={
            "choices": [{
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
        })

    async def check_request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle_request)) as client:
            with pytest.raises(LLMRequestError) as caught:
                await answer_question(client, chat_settings, ChatRequest(question="Test"))
        assert str(caught.value) == "模型未返回可展示的回答内容。"

    asyncio.run(check_request())


@pytest.mark.parametrize("question", ["", "   ", "x" * 1001])
def test_question_validation(question):
    with pytest.raises(ValidationError):
        ChatRequest(question=question)


def test_answer_question_propagates_model_error(chat_settings):
    def handle_request(request):
        return httpx.Response(429)

    async def check_request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle_request)) as client:
            with pytest.raises(LLMRequestError) as caught:
                await answer_question(client, chat_settings, ChatRequest(question="Test"))
        assert str(caught.value) == "模型服务返回 HTTP 429。"

    asyncio.run(check_request())
