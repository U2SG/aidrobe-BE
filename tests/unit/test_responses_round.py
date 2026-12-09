"""Responses API round codec recovery preserves only the pending continuation."""

import pytest

from app.infrastructure.llm.responses_round import ResponsesRoundCodec


def test_restore_resumes_after_the_last_checkpointed_tool_round() -> None:
    codec = ResponsesRoundCodec()
    codec.restore(
        response_id="resp_2",
        pending_call_ids=["call_2"],
        seen_call_ids=["call_1", "call_2"],
        seen_response_ids=["resp_1", "resp_2"],
        cursor=3,
        stored=True,
    )
    payload = {
        "model": "gpt-5.2",
        "messages": [
            {"role": "system", "content": "designer"},
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call_2"}]},
            {"role": "tool", "tool_call_id": "call_2", "content": "{\"items\":[]}"},
        ],
        "tool_choice": "none",
        "response_format": {"type": "json_object"},
    }

    wire = codec.encode(payload)

    assert wire["previous_response_id"] == "resp_2"
    assert wire["input"][0] == {
        "type": "function_call_output", "call_id": "call_2", "output": "{\"items\":[]}",
    }
    assert wire["input"][1]["role"] == "developer"
    assert "tools" not in wire


def test_restore_rejects_unstored_or_inconsistent_response_chains() -> None:
    codec = ResponsesRoundCodec()
    with pytest.raises(ValueError, match="invalid Responses API chain"):
        codec.restore(
            response_id="resp_2",
            pending_call_ids=["call_2"],
            seen_call_ids=["call_1", "call_2"],
            seen_response_ids=["resp_1", "resp_2"],
            cursor=3,
            stored=False,
        )
