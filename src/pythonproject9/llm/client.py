import asyncio
from typing import Any

import httpx

from pythonproject9.config import LLMSettings
from pydantic import ValidationError
from pythonproject9.schemas.llm import ChatCompletionResponse

class LLMRequestError(Exception):
    """模型请求失败或返回了无法解析的响应。"""


class LLMTimeoutError(LLMRequestError):
    """模型请求超过时限。"""


async def request_chat_completion(
        client: httpx.AsyncClient,
        settings: LLMSettings,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
) -> ChatCompletionResponse:
    api_key = settings.api_key.get_secret_value().strip()
    if not api_key:
        raise LLMRequestError("尚未配置模型 API Key。")

    url = str(settings.base_url).rstrip("/") + "/chat/completions"

    body: dict[str, Any] = {
        "model": settings.model,
        "messages": messages,
        "max_tokens": settings.max_output_tokens,
        "stream": False,
    }

    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    try:
        async with asyncio.timeout(settings.timeout_seconds):
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                },
                json=body,
                timeout=settings.timeout_seconds,
            )
            response.raise_for_status()

    except (TimeoutError, httpx.TimeoutException) as exc:
        raise LLMTimeoutError("模型请求超时。") from exc

    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise LLMRequestError(
            f"模型服务返回 HTTP {status_code}。"
        ) from exc

    except httpx.RequestError as exc:
        raise LLMRequestError("暂时无法连接模型服务。") from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise LLMRequestError("模型服务返回了无效的 JSON。") from exc

    if not isinstance(payload, dict):
        raise LLMRequestError("模型服务返回的 JSON 必须是对象。")

    try:
        return ChatCompletionResponse.model_validate(payload)
    except ValidationError as exc:
        raise LLMRequestError("模型服务返回的数据结构不完整或不合法。") from exc
