import pytest

from pythonproject9.schemas.llm import ChatCompletionResponse


@pytest.mark.parametrize("include_content", [True, False])
def test_tool_call_response_preserves_execution_fields(include_content):
    message = {
        "role": "assistant",
        "tool_calls": [{
            "id": "call_001",
            "type": "function",
            "function": {"name": "get_memory", "arguments": "{}"},
        }],
    }
    if include_content:
        message["content"] = None
    payload = {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
    result = ChatCompletionResponse.model_validate(payload)
    assistant = result.choices[0].message
    assert assistant.content is None
    assert len(assistant.tool_calls) == 1
    tool = assistant.tool_calls[0]
    assert tool.id == "call_001"
    assert tool.function.name == "get_memory"
    assert tool.function.arguments == "{}"
    assert result.choices[0].finish_reason == "tool_calls"
    assert result.usage is None
    assert result.model_dump(mode="json", exclude_unset=True) == payload
