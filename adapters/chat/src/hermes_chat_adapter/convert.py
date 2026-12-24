"""The two translations: the loop's transcript and tool specs to a chat completions request, and a reply back to a `Turn`.

Pure functions: no client, no clock, no state. Anything that does not fit is a ModelCallFailed, never a guess.
"""
import json
import math
from typing import Any, Mapping

from hermes_agent import Message, ToolCall, Turn
from secbase.core.tools import RequestPolicy, check_model_request

from .errors import ModelCallFailed
from .profiles import Profile

FINISH_REASONS = ("stop", "tool_calls", "length", "content_filter")      # reported as they are; any other is "other"
USABLE_FINISH = ("stop", "tool_calls")                                    # every other reason gives an empty Turn
UNKNOWN_TOOL = "(unknown)"                                                # the loop's name for a result of a tool it does not have
MAX_ARGUMENT_TEXT = 100_000                                               # one call's argument string, before it is parsed


def _bad(kind: str = "bad_transcript") -> ModelCallFailed:
    return ModelCallFailed(kind)


def policy(profile: Profile) -> RequestPolicy:
    """Exactly what may be sent. secbase's default refuses `tools`; having them is the point here, so the adapter says so."""
    return RequestPolicy(allowed_keys=profile.allowed_keys, forbidden_keys=RequestPolicy().forbidden_keys - {"tools"})


# ------------------------------------------------------------------------------------------------ tools
def _schema(spec: Mapping, dropped: frozenset) -> dict:
    kind = spec["kind"]
    if kind in ("str", "path", "url"):
        out: dict = {"type": "string", "maxLength": spec["max_len"]}
    elif kind in ("int", "float"):
        out = {"type": "integer" if kind == "int" else "number"}
        for bound in ("minimum", "maximum"):
            if bound in spec:
                out[bound] = spec[bound]
    elif kind == "bool":
        out = {"type": "boolean"}
    elif kind == "enum":
        out = {"type": "string", "enum": list(spec["choices"])}
    else:
        raise _bad()
    return {key: value for key, value in out.items() if key not in dropped}


def tool_definitions(tools: tuple, profile: Profile) -> list:
    """The loop's tool specs as JSON Schema. Guidance for the model only: `ToolRunner` alone decides about arguments."""
    out = []
    for tool in tools:
        params = tool["parameters"]
        schema = {"type": "object",
                  "properties": {name: _schema(spec, profile.dropped_keywords) for name, spec in params.items()},
                  "required": [name for name, spec in params.items() if spec["required"]]}
        if "additionalProperties" not in profile.dropped_keywords:
            schema["additionalProperties"] = False
        out.append({"type": "function",
                    "function": {"name": tool["name"], "description": tool["description"], "parameters": schema}})
    return out


# ------------------------------------------------------------------------------------------------ transcript
def _stored_message(state: str, message: Message) -> dict:
    """An earlier reply, as it was kept. It must still be a reply of this shape, asking for the calls the loop says it did."""
    try:
        stored = json.loads(state)
        if not (isinstance(stored, dict) and set(stored) <= {"role", "content", "tool_calls"} and stored["role"] == "assistant"):
            raise _bad()
        if "content" in stored and not isinstance(stored["content"], str):
            raise _bad()
        calls = stored.get("tool_calls", [])
        if not all(isinstance(c["id"], str) and c["id"] for c in calls):
            raise _bad()
        if [c["function"]["name"] for c in calls] != [c.name for c in message.calls]:
            raise _bad()
        if not calls and "content" not in stored:
            raise _bad()
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise _bad() from None
    return stored


def _rebuilt_message(message: Message, numbered: int, profile: Profile) -> dict:
    """An earlier reply of a transcript made by hand, which has none stored."""
    if message.calls and profile.signatures:                 # there is no signature to send back and none is invented
        raise _bad()
    out: dict = {"role": "assistant"}
    if message.content:
        out["content"] = message.content
    if message.calls:
        out["tool_calls"] = [{"id": f"hx_{numbered + offset}", "type": "function",
                              "function": {"name": call.name,
                                           "arguments": json.dumps(dict(call.arguments), ensure_ascii=False,
                                                                   separators=(",", ":"), allow_nan=False)}}
                             for offset, call in enumerate(message.calls, start=1)]
    if len(out) == 1:
        raise _bad()
    return out


def messages_from(system: str, transcript: tuple, profile: Profile) -> list:
    """The conversation as the API wants it. Tool results follow the reply that asked for them, paired by position, one for
    one; adjacent user texts become one message."""
    out: list = [{"role": "system", "content": system}]
    texts: list = []                       # user texts not yet written
    numbered = 0                           # calls seen so far, for the ids of rebuilt turns

    def flush() -> None:
        if texts:
            if out[-1]["role"] == "tool":                  # a user text after tool results would be read as the user speaking
                raise _bad()
            out.append({"role": "user", "content": "\n\n".join(texts)})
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
        if out[-1]["role"] not in ("user", "tool"):
            raise _bad()
        sent = (_stored_message(message.provider_state, message) if message.provider_state
                else _rebuilt_message(message, numbered, profile))
        out.append(sent)
        asked = sent.get("tool_calls", [])
        numbered += len(asked)
        for call in asked:
            if index >= len(transcript) or transcript[index].role != "tool":
                raise _bad()
            result = transcript[index]
            index += 1
            name = call["function"]["name"]
            if result.name not in (name, UNKNOWN_TOOL):
                raise _bad()
            entry = {"role": "tool", "tool_call_id": call["id"], "content": result.content}
            if profile.result_name:
                entry["name"] = name
            out.append(entry)
    flush()
    if out[-1]["role"] not in ("user", "tool"):            # the reply must answer the user's side; no prefilled reply
        raise _bad()
    return out


def build_request(system: str, transcript: tuple, tools: tuple, *, profile: Profile, model: str, max_tokens: int,
                  effort: str) -> dict:
    """One request, or ModelCallFailed("bad_transcript"): nothing is sent from something that does not fit."""
    try:
        request = {"model": model, "messages": messages_from(system, transcript, profile), "max_completion_tokens": max_tokens,
                   "reasoning_effort": effort, **dict(profile.extra)}
        if tools:
            request["tools"] = tool_definitions(tools, profile)
        return check_model_request(request, policy(profile))
    except ModelCallFailed:
        raise
    except Exception:                                      # noqa: BLE001 - a transcript of the wrong shape, whatever it raised
        raise _bad() from None


# ------------------------------------------------------------------------------------------------ reply
def _pairs(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):                               # which value was meant is not for the adapter to choose
        raise _bad("bad_response")
    return out


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _bad("bad_response")
    return value


def _not_json(_word: str):
    raise _bad("bad_response")                               # NaN, Infinity


def _arguments(text: Any) -> dict:
    """The argument string as an object, so that what runs is what was written."""
    if not isinstance(text, str) or len(text) > MAX_ARGUMENT_TEXT:
        raise _bad("bad_response")
    value = json.loads(text, object_pairs_hook=_pairs, parse_float=_finite, parse_constant=_not_json)
    if not isinstance(value, dict):
        raise _bad("bad_response")
    return value


def _call(entry: Any, profile: Profile) -> tuple:
    """(the ToolCall the loop is given, the entry kept to be sent back)."""
    call_id, function = entry["id"], entry["function"]
    name, text = function["name"], function["arguments"]
    if entry["type"] != "function" or not (isinstance(call_id, str) and call_id and isinstance(name, str)):
        raise _bad("bad_response")
    arguments = _arguments(text)
    kept = {"id": call_id, "type": "function", "function": {"name": name, "arguments": text}}
    if profile.signatures:
        google = _object(_object(entry.get("extra_content")).get("google"))
        if "thought_signature" in google:
            signature = google["thought_signature"]
            if not isinstance(signature, str):
                raise _bad("bad_response")
            kept["extra_content"] = {"google": {"thought_signature": signature}}
    return ToolCall(name, arguments, call_id), kept


def _object(value: Any) -> dict:
    """A field that may be absent, and otherwise must be an object."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _bad("bad_response")
    return value


def turn_from(reply: Any, profile: Profile) -> Turn:
    """A reply as a Turn. A truncated, filtered or unexplained reply is an empty Turn and its content is not even read, so no
    tool runs from it; one that can not be read is ModelCallFailed("bad_response")."""
    try:
        choices = reply["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise _bad("bad_response")
        finish = choices[0].get("finish_reason")
        if finish not in USABLE_FINISH:
            return Turn()
        message = choices[0]["message"]
        role, content, asked = message.get("role", "assistant"), message.get("content"), message.get("tool_calls")
        if role != "assistant" or not (content is None or isinstance(content, str)) or not (asked is None
                                                                                          or isinstance(asked, list)):
            raise _bad("bad_response")
        if bool(asked) != (finish == "tool_calls"):          # calls under another reason, or the reason without a call
            return Turn()
        calls, kept = [], []
        for entry in asked or []:
            call, keep = _call(entry, profile)
            calls.append(call)
            kept.append(keep)
        if len({call.id for call in calls}) != len(calls):
            raise _bad("bad_response")
        if not content and not calls:
            return Turn()
        state: dict = {"role": "assistant"}
        if content:
            state["content"] = content
        if kept:
            state["tool_calls"] = kept
        stored = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ModelCallFailed:
        raise
    except Exception:                                      # noqa: BLE001 - missing fields, unexpected types, bad JSON
        raise _bad("bad_response") from None
    return Turn(content or "", tuple(calls), stored)


def finish_reason(reply: Any) -> str:
    """The finish reason as a fixed word, for the call report: "" when there is none to read."""
    try:
        finish = reply["choices"][0]["finish_reason"]
    except Exception:                                      # noqa: BLE001
        return ""
    if finish is None:
        return ""
    return finish if isinstance(finish, str) and finish in FINISH_REASONS else "other"
