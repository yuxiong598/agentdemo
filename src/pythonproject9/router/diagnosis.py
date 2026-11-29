import asyncio

import httpx
from fastapi import APIRouter, HTTPException, Request

from pythonproject9.agent.loop import AgentError
from pythonproject9.agent.runner import run_graph_agent
from pythonproject9.config import LLMSettings
from pythonproject9.llm.client import LLMRequestError
from pythonproject9.schemas.chat import ChatReply, ChatRequest


router = APIRouter(prefix="/diagnosis", tags=["故障诊断"])


@router.post("", response_model=ChatReply)
async def diagnose(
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
            detail="已有模型任务正在执行，请稍后重试。",
        )

    async with lock:
        try:
            return await run_graph_agent(
                client,
                settings,
                payload,
                cpu_sampler=request.app.state.cpu_sampler,
            )
        except AgentError as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
            ) from exc
        except LLMRequestError as exc:
            raise HTTPException(
                status_code=502,
                detail=str(exc),
            ) from exc
