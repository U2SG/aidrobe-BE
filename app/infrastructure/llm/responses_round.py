"""Native Responses API round codec for the shared bounded stylist loop.

Response chains are scoped to one Ask turn. No provider conversation ID is
accepted from clients or reused across turns. Durable recovery restores the
last stored response ID and replays only explicitly replay-safe local tools.
"""

from typing import Any


class ResponsesRoundCodec:
    """Map the internal tool-loop representation to native Responses items."""

    def __init__(self) -> None:
        self.response_id: str | None = None
        self.cursor = 2
        self.pending_call_ids: set[str] = set()
        self.seen_call_ids: set[str] = set()
        self.seen_response_ids: set[str] = set()
        self.tools_enabled = False
        self.chain_stored = True

    def restore(
        self,
        *,
        response_id: str,
        pending_call_ids: list[str],
        seen_call_ids: list[str],
        seen_response_ids: list[str],
        cursor: int,
        stored: bool,
    ) -> None:
        if (
            not response_id or not stored or cursor < 2
            or not seen_response_ids or seen_response_ids[-1] != response_id
            or len(set(seen_response_ids)) != len(seen_response_ids)
            or len(set(seen_call_ids)) != len(seen_call_ids)
            or len(set(pending_call_ids)) != len(pending_call_ids)
            or not set(pending_call_ids).issubset(seen_call_ids)
        ):
            raise ValueError("Cannot restore an invalid Responses API chain")
        self.response_id = response_id
        self.pending_call_ids = set(pending_call_ids)
        self.seen_call_ids = set(seen_call_ids)
        self.seen_response_ids = set(seen_response_ids)
        self.cursor = cursor
        self.chain_stored = stored
        self.tools_enabled = bool(pending_call_ids)

    def encode(self, payload: dict[str, Any]) -> dict[str, Any]:
        messages = payload["messages"]
        json_mode = payload.get("response_format") == {"type": "json_object"}
        if self.response_id is None:
            question = messages[1]["content"]
            if json_mode and "json" not in question.lower():
                question = f"Please answer the following request in json format:\n{question}"
            inputs: list[dict[str, Any]] = [{"role": "user", "content": question}]
        else:
            if not self.chain_stored:
                raise ValueError("Responses tool continuation is not stored")
            inputs = [
                {"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]}
                for message in messages[self.cursor:] if message["role"] == "tool"
            ]
            returned_ids = {item["call_id"] for item in inputs}
            if returned_ids != self.pending_call_ids or len(inputs) != len(returned_ids):
                raise ValueError("Responses function-call outputs do not cover the pending calls")
            # Instructions alone do not satisfy the JSON-mode input validator.
            # A format-only repair has no new tool outputs; give it an explicit
            # input message rather than regenerating the previous turn.
            if json_mode or not inputs:
                inputs.append({
                    "role": "developer",
                    "content": ("When returning the final answer, return one JSON object."
                                if json_mode else "Finish the answer using the existing evidence."),
                })
        self.cursor = len(messages)

        native: dict[str, Any] = {
            "model": payload["model"],
            "instructions": messages[0]["content"],
            "input": inputs,
            "store": True,
        }
        if self.response_id is not None:
            native["previous_response_id"] = self.response_id
        if type(payload.get("max_tokens")) is int:
            native["max_output_tokens"] = payload["max_tokens"]
        choice = payload.get("tool_choice", "none")
        offered = payload.get("tools", [])
        self.tools_enabled = bool(offered) and choice != "none"
        if self.tools_enabled:
            native["tools"] = [
                {"type": "function", **tool["function"], "strict": False} for tool in offered
            ]
            native["parallel_tool_calls"] = False
            native["tool_choice"] = (
                {"type": "function", "name": choice["function"]["name"]}
                if isinstance(choice, dict) else choice
            )
        if json_mode:
            native["text"] = {"format": {"type": "json_object"}}
        return native

    def decode(self, data: dict[str, Any]) -> dict[str, Any]:
        response_id = data.get("id")
        output = data.get("output")
        if (data.get("status") != "completed" or not isinstance(response_id, str)
                or not response_id or response_id in self.seen_response_ids
                or not isinstance(output, list)):
            raise ValueError("Invalid or incomplete Responses tool round")
        calls: list[dict[str, Any]] = []
        chunks: list[str] = []
        for item in output:
            if not isinstance(item, dict):
                raise ValueError("Invalid Responses output item")
            kind = item.get("type")
            if kind == "function_call":
                call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
                if (not self.tools_enabled or not isinstance(call_id, str) or not call_id
                        or call_id in self.seen_call_ids or not isinstance(name, str) or not name
                        or not isinstance(arguments, str) or calls):
                    # Native parallel_tool_calls=false; an unexpected extra or
                    # repeated ID must not dispatch a local tool or be repaired
                    # by sending a partial batch of function outputs.
                    raise ValueError("Unexpected Responses function call")
                calls.append({"id": call_id, "type": "function",
                              "function": {"name": name, "arguments": arguments}})
            elif kind == "message":
                content = item.get("content")
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "refusal":
                            raise ValueError("Responses provider refused the request")
                        if (isinstance(part, dict) and part.get("type") == "output_text"
                                and isinstance(part.get("text"), str)):
                            chunks.append(part["text"])
            elif kind != "reasoning":
                raise ValueError("Unsupported Responses output item")
        if data.get("store") is not True:
            # Do not attempt a fresh generation when the provider cannot retain
            # the chain. A completed plain final answer needs no continuation.
            if calls or not chunks:
                raise ValueError("Responses tool continuation is not stored")
        self.chain_stored = data.get("store") is True
        self.response_id = response_id
        self.seen_response_ids.add(response_id)
        self.pending_call_ids = {call["id"] for call in calls}
        self.seen_call_ids.update(self.pending_call_ids)
        message: dict[str, Any] = {"role": "assistant", "content": "".join(chunks)}
        if calls:
            message["tool_calls"] = calls
        return {"choices": [{"message": message}]}
