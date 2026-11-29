import asyncio

import httpx
from fastapi import APIRouter, HTTPException, Request

from pythonproject9.config import LLMSettings
from pythonproject9.llm.client import LLMRequestError
from pythonproject9.schemas.chat import ChatReply, ChatRequest
from pythonproject9.service.chat import answer_question


router = APIRouter(prefix="/chat", tags=["运维问答"])


@router.post("", response_model=ChatReply)
async def chat(
    payload: ChatRequest,
    request: Request,
) -> ChatReply:
    settings: LLMSettings = request.app.state.llm_settings
    client: httpx.AsyncClient = request.app.state.llm_client
    lock: asyncio.Lock = request.app.state.chat_lock

    if not settings.api_key.get_secret_value().strip():
        raise HTTPException(
            status_code=503,
            detail="尚未配置模型 API Key。",
        )

    if lock.locked():
        raise HTTPException(
            status_code=429,
            detail="已有问答任务正在执行，请稍后重试。",
        )

    async with lock:
        try:
            return await answer_question(client, settings, payload)
        except LLMRequestError as exc:
            raise HTTPException(
                status_code=502,
                detail=str(exc),
            ) from exc