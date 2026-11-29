import httpx

from pythonproject9.config import LLMSettings
from pythonproject9.llm.client import (
    LLMRequestError,
    request_chat_completion,
)
from pythonproject9.schemas.chat import ChatReply, ChatRequest


SYSTEM_PROMPT = (
    "你是个人服务器运维助手，使用中文回答。"
    "根据用户提供的信息解释问题，并说明需要进一步检查的证据。"
    "当前请求未提供实时服务器数据时，应明确说明缺少哪些数据。"
    "诊断结论必须与已有证据对应，区分事实和待验证的推测。"
)


async def answer_question(
    client: httpx.AsyncClient,
    settings: LLMSettings,
    request: ChatRequest,
) -> ChatReply:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": request.question},
    ]

    result = await request_chat_completion(
        client,
        settings,
        messages,
    )

    choice = result.choices[0]
    content = choice.message.content

    if content is None or not content.strip():
        raise LLMRequestError("模型未返回可展示的回答内容。")

    return ChatReply(
        answer=content.strip(),
        finish_reason=choice.finish_reason,
        usage=result.usage,
    )