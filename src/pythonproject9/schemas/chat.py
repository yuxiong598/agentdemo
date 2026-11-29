from typing import Annotated

from pydantic import BaseModel, StringConstraints

from pythonproject9.schemas.llm import TokenUsage


class ChatRequest(BaseModel):
    question: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=1000,
        ),
    ]


class ChatReply(BaseModel):
    answer: str
    finish_reason: str
    usage: TokenUsage | None