"""The two translations: the loop's transcript and tool specs to a Messages request, and a reply back to a `Turn`.

Pure functions: no client, no clock, no state. Anything that does not fit is a ModelCallFailed, never a guess.
"""
import json
from typing import Any, Mapping

from hermes_agent import Message, ToolCall, Turn
from secbase.core.tools import RequestPolicy, check_model_request

from .errors import ModelCallFailed

# Exactly what may be sent. secbase's default refuses `tools`; having them is the point here, so the adapter says so.
POLICY = RequestPolicy(allowed_keys=frozenset({"model", "max_tokens", "system", "messages", "tools", "output_config"}),
                       forbidden_keys=RequestPolicy().forbidden_keys - {"tools"})

USABLE_STOPS = ("end_turn", "stop_sequence", "tool_use")          # every other reason gives an empty Turn
KNOWN_STOPS = USABLE_STOPS + ("max_tokens", "model_context_window_exceeded", "refusal", "pause_turn", "schema_enforcement_failed",
                              "server_timeout")
UNKNOWN_TOOL = "(unknown)"                                        # the loop's name for a result of a tool it does not have


def _bad(kind: str = "bad_transcript") -> ModelCallFailed:
    return ModelCallFailed(kind)


# ------------------------------------------------------------------------------------------------ tools
def _schema(spec: Mapping) -> dict:
    kind = spec["kind"]
    if kind in ("str", "path", "url"):
        return {"type": "string", "maxLength": spec["max_len"]}
    if kind in ("int", "float"):
        out: dict = {"type": "integer" if kind == "int" else "number"}
        for bound in ("minimum", "maximum"):
            if bound in spec:
                out[bound] = spec[bound]
        return out
    if kind == "bool":
        return {"type": "boolean"}
    if kind == "enum":
        return {"type": "string", "enum": list(spec["choices"])}
    raise _bad()


def tool_definitions(tools: tuple) -> list:
    """The loop's tool specs as JSON Schema. Guidance for the model only: `ToolRunner` alone decides about arguments."""
    out = []
    for tool in tools:
        params = tool["parameters"]
        out.append({"name": tool["name"], "description": tool["description"],
                    "input_schema": {"type": "object", "properties": {name: _schema(spec) for name, spec in params.items()},
                                     "required": [name for name, spec in params.items() if spec["required"]],
                                     "additionalProperties": False}})
    return out


# ------------------------------------------------------------------------------------------------ transcript
def _stored_blocks(state: str) -> list:
    try:
        blocks = json.loads(state)
    except (ValueError, RecursionError):
        raise _bad() from None
    if not isinstance(blocks, list) or not blocks or not all(isinstance(b, dict) and isinstance(b.get("type"), str) for b in blocks):
        raise _bad()
    return blocks


def _assistant_blocks(message: Message, numbered: int) -> list:
    """The content of an earlier reply: exactly as stored, or rebuilt when a transcript was made by hand and has none."""
    if message.provider_state:
        blocks = _stored_blocks(message.provider_state)
        asked = [b.get("name") for b in blocks if b["type"] == "tool_use"]
        if asked != [c.name for c in message.calls] or not all(isinstance(b.get("id"), str) and b["id"]
                                                              for b in blocks if b["type"] == "tool_use"):
            raise _bad()
        return blocks
    blocks = [{"type": "text", "text": message.content}] if message.content else []
    for offset, call in enumerate(message.calls, start=1):
        blocks.append({"type": "tool_use", "id": f"hx_{numbered + offset}", "name": call.name, "input": dict(call.arguments)})
    if not blocks:
        raise _bad()
    return blocks


def messages_from(transcript: tuple) -> list:
    """The conversation as the API wants it. Tool results are paired with the calls before them by position, one for one, all in
    one user message with nothing after them; adjacent user texts become one message."""
    out: list = []
    texts: list = []                       # user texts not yet written
    numbered = 0                           # calls seen so far, for the ids of rebuilt turns

    def flush() -> None:
        if texts:
            if out and out[-1]["role"] == "user":          # a user text after tool results would be read as the user speaking
                raise _bad()
            content = texts[0] if len(texts) == 1 else [{"type": "text", "text": t} for t in texts]
            out.append({"role": "user", "content": content})
            texts.clear()

    index = 0
    while index < len(transcript):
        message = transcript[index]
        index += 1
        if message.role == "user":
            texts.append(message.content)
            continue
        if message.role != "assistant":                    # a result with no call before it
            raise _bad()
        flush()
        if not out or out[-1]["role"] != "user":
            raise _bad()
        blocks = _assistant_blocks(message, numbered)
        out.append({"role": "assistant", "content": blocks})
        uses = [b for b in blocks if b["type"] == "tool_use"]
        numbered += len(uses)
        if not uses:
            continue
        results = []
        for use in uses:
            if index >= len(transcript) or transcript[index].role != "tool":
                raise _bad()
            result = transcript[index]
            index += 1
            if result.name not in (use["name"], UNKNOWN_TOOL):
                raise _bad()
            results.append({"type": "tool_result", "tool_use_id": use["id"], "content": result.content})
        out.append({"role": "user", "content": results})
    flush()
    if not out or out[-1]["role"] != "user":               # the reply must answer the user's side; no prefilled reply
        raise _bad()
    return out


def build_request(system: str, transcript: tuple, tools: tuple, *, model: str, max_tokens: int, effort: str) -> dict:
    """One Messages request, or ModelCallFailed("bad_transcript"): nothing is sent from something that does not fit."""
    try:
        request = {"model": model, "max_tokens": max_tokens, "system": system, "messages": messages_from(transcript),
                   "output_config": {"effort": effort}}
        if tools:
            request["tools"] = tool_definitions(tools)
        return check_model_request(request, POLICY)
    except ModelCallFailed:
        raise
    except Exception:                                      # noqa: BLE001 - a transcript of the wrong shape, whatever it raised
        raise _bad() from None


# ------------------------------------------------------------------------------------------------ reply
def turn_from(stop_reason: Any, content: Any) -> Turn:
    """A reply as a Turn. A truncated, refused or unexplained reply is an empty Turn and its content is not even read, so no
    tool runs from it; one that can not be read is ModelCallFailed("bad_response")."""
    if stop_reason not in USABLE_STOPS:
        return Turn()
    try:
        blocks = [block.to_dict() for block in content]
        texts, calls, seen = [], [], set()
        for block in blocks:
            kind = block["type"]
            if not isinstance(kind, str):
                raise _bad("bad_response")
            if kind == "text":
                if not isinstance(block["text"], str):
                    raise _bad("bad_response")
                texts.append(block["text"])
            elif kind == "tool_use":
                name, call_id, arguments = block["name"], block["id"], block["input"]
                if not (isinstance(name, str) and isinstance(call_id, str) and call_id and isinstance(arguments, dict)):
                    raise _bad("bad_response")
                if call_id in seen:
                    raise _bad("bad_response")
                seen.add(call_id)
                calls.append(ToolCall(name, arguments, call_id))
        if bool(calls) != (stop_reason == "tool_use"):     # calls under another reason, or the reason without a call
            return Turn()
        state = json.dumps(blocks, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ModelCallFailed:
        raise
    except Exception:                                      # noqa: BLE001 - missing fields, unexpected types
        raise _bad("bad_response") from None
    return Turn("".join(texts), tuple(calls), state)
