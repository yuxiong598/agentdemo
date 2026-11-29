from pythonproject9.agent.loop import AGENT_SYSTEM_PROMPT
from pythonproject9.agent.runner import build_initial_state
from pythonproject9.schemas.chat import ChatRequest
from pythonproject9.schemas.llm import TokenUsage


def test_build_initial_state_sets_defaults():
    state = build_initial_state(ChatRequest(question="How much memory is in use?"))

    assert state["messages"] == [
        {"role": "system", "content": AGENT_SYSTEM_PROMPT},
        {"role": "user", "content": "How much memory is in use?"},
    ]
    assert state["model_calls"] == 0
    assert state["tool_calls_used"] == 0
    assert state["total_usage"] == TokenUsage(
        prompt_tokens=0, completion_tokens=0, total_tokens=0
    )
    assert state["usage_complete"] is True
    assert state["last_response"] is None
    assert state["reply"] is None


def test_build_initial_state_keeps_requests_independent():
    first = build_initial_state(ChatRequest(question="Check memory"))
    second = build_initial_state(ChatRequest(question="Check disk"))

    assert first["messages"] is not second["messages"]
    assert first["messages"][0] is not second["messages"][0]
    assert first["total_usage"] is not second["total_usage"]
    assert first["messages"][1]["content"] == "Check memory"
    assert second["messages"][1]["content"] == "Check disk"
