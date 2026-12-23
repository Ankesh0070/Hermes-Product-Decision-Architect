"""Mutation checks for the adapter: switch one rule off at a time and confirm the adapter's own tests notice.

    cd adapters/claude
    python tools/mutation_check.py            # all
    python tools/mutation_check.py A3 A4      # some

The same method as agent/tools/mutation_check.py. SAFETY: it edits files under src/hermes_claude_adapter in place and restores each
one in a `finally` block, then compares hashes. Run it with nothing else running tests; if it is interrupted, restore `src` from
git. It is a development tool: it is not run by CI and not shipped in the wheel. It needs `hermes_agent` and `secbase` to be
importable (installed, or taken from this repository by tests/conftest.py).
"""
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "hermes_claude_adapter"

A, C, E = "adapter.py", "convert.py", "errors.py"
M = [
    ("A1 tools stay forbidden but every other default is dropped", C, 'RequestPolicy().forbidden_keys - {"tools"}', "frozenset()"),
    ("A2 a key outside the list may be sent", C, '"tools", "output_config"}),', '"tools", "output_config", "temperature"}),'),
    ("A3 the request is not checked against the policy", C, "return check_model_request(request, POLICY)", "return request"),
    ("A4 an empty tools list is sent", C, "        if tools:\n", "        if True:\n"),
    ("A5 the effort is not sent", C, '"output_config": {"effort": effort}}', '"output_config": {}}'),
    ("A6 a string has no length limit", C, '{"type": "string", "maxLength": spec["max_len"]}', '{"type": "string"}'),
    ("A7 integers are sent as numbers", C, '"integer" if kind == "int" else "number"', '"number"'),
    ("A8 bounds are dropped", C, "                out[bound] = spec[bound]\n", "                pass\n"),
    ("A9 an unknown kind becomes a string", C, "        return {\"type\": \"string\", \"enum\": list(spec[\"choices\"])}\n    raise _bad()\n",
     "        return {\"type\": \"string\", \"enum\": list(spec[\"choices\"])}\n    return {\"type\": \"string\"}\n"),
    ("A10 optional parameters are required", C, 'if spec["required"]]', "if True]"),
    ("A11 extra arguments are invited", C, '"additionalProperties": False', '"additionalProperties": True'),
    ("A12 stored blocks are not checked for their shape", C,
     'not all(isinstance(b, dict) and isinstance(b.get("type"), str) for b in blocks)', "False"),
    ("A13 stored calls need not match the loop's", C, "if asked != [c.name for c in message.calls] or not all(", "if not all("),
    ("A14 a stored call needs no id", C, "                                                              for b in blocks if b[\"type\"] == \"tool_use\"):",
     "                                                              for b in ()):"),
    ("A15 the stored reply is not used", C, "    if message.provider_state:\n", "    if False:\n"),
    ("A16 rebuilt ids repeat across turns", C, "        numbered += len(uses)\n", "        pass\n"),
    ("A17 the note of a rebuilt turn is lost", C, '[{"type": "text", "text": message.content}] if message.content else []', "[]"),
    ("A18 an empty reply is accepted", C, "    if not blocks:\n        raise _bad()\n", "    if False:\n        raise _bad()\n"),
    ("A19 a user text may follow tool results", C, 'if out and out[-1]["role"] == "user":', "if False:"),
    ("A20 a result with no call is taken as an assistant turn", C, '        if message.role != "assistant":                    # a result with no call before it\n            raise _bad()\n',
     '        if False:\n            raise _bad()\n'),
    ("A21 a conversation may start with a reply", C, '        if not out or out[-1]["role"] != "user":\n            raise _bad()\n        blocks',
     '        if False:\n            raise _bad()\n        blocks'),
    ("A22 a result may answer another tool", C, 'if result.name not in (use["name"], UNKNOWN_TOOL):', "if False:"),
    ("A23 a missing result is not noticed", C, 'if index >= len(transcript) or transcript[index].role != "tool":', "if index >= len(transcript):"),
    ("A24 a conversation may end with a reply", C, '    if not out or out[-1]["role"] != "user":               # the reply must',
     '    if not out:               # the reply must'),
    ("A25 an unfinished reply is read", C, "    if stop_reason not in USABLE_STOPS:\n        return Turn()\n", "    if False:\n        return Turn()\n"),
    ("A26 a cut reply counts as finished", C, 'USABLE_STOPS = ("end_turn", "stop_sequence", "tool_use")', 'USABLE_STOPS = ("end_turn", "stop_sequence", "tool_use", "max_tokens")'),
    ("A27 calls are run whatever the reason says", C, 'if bool(calls) != (stop_reason == "tool_use"):', "if False:"),
    ("A28 two calls may share an id", C, '                if call_id in seen:\n', '                if False:\n'),
    ("A29 a call needs no id", C, "isinstance(call_id, str) and call_id and isinstance", "isinstance(call_id, str) and isinstance"),
    ("A30 the reply is not kept for replay", C, 'return Turn("".join(texts), tuple(calls), state)', 'return Turn("".join(texts), tuple(calls))'),
    ("A31 non-ascii text is escaped in the stored reply", C, "ensure_ascii=False, separators", "ensure_ascii=True, separators"),
    ("A32 values that are not JSON are stored", C, "allow_nan=False)", "allow_nan=True)"),
    ("A33 a type that is not a string is skipped", C, '            if not isinstance(kind, str):\n                raise _bad("bad_response")\n', '            pass\n'),
    ("A34 a tool spec of the wrong shape is not a fixed word", C, "        raise _bad() from None\n\n\n# ------------------------------------------------------------------------------------------------ reply",
     "        raise\n\n\n# ------------------------------------------------------------------------------------------------ reply"),
    ("A35 a timeout is a connection failure", E, 'if names & {"APITimeoutError", "TimeoutError"}:', "if names & set():"),
    ("A36 a connection failure is unknown", E, 'if names & {"APIConnectionError", "ConnectionError"}:', "if names & set():"),
    ("A37 overload is a plain server error", E, '529: "overloaded", ', ""),
    ("A38 a server error is unknown", E, 'return "server" if 500 <= status <= 599 else "unknown"', 'return "unknown"'),
    ("A39 a status that is not an int is used", E, "if type(status) is not int:", "if status is None:"),
    ("A40 any word can be a kind", E, 'self.kind = kind if kind in KINDS else "unknown"', "self.kind = kind"),
    ("A41 the provider's error stays chained", A, '            kind = classify(exc)\n        if kind:',
     '            raise ModelCallFailed(classify(exc))\n        if kind:'),
    ("A42 an ordinary exception is passed through", A, "            kind = classify(exc)\n", "            raise\n"),
    ("A43 an unreadable reply is an empty one", A, "            kind = err.kind\n        self._report(", "            turn = Turn()\n        self._report("),
    ("A44 a failed call is not reported", A, '            self._report(CallInfo(self.model, "", kind, seconds=self._since(began)))\n', "            pass\n"),
    ("A45 a refused transcript is not reported", A, '            self._report(CallInfo(self.model, "", err.kind))\n', "            pass\n"),
    ("A46 a broken listener ends the run", A, "        except Exception:                                    # noqa: BLE001 - a broken listener does not change the run\n            pass\n",
     "        except ZeroDivisionError:\n            pass\n"),
    ("A47 an odd model name is repeated", A, "            served = self.model\n", "            pass\n"),
    ("A48 an odd stop reason is repeated", A, 'reason = stop_reason if stop_reason in KNOWN_STOPS else "other"', "reason = stop_reason"),
    ("A49 negative token counts are kept", A, "if type(value) is int and value >= 0 else 0", "if type(value) is int else 0"),
    ("A50 max_tokens is not bounded", A, "or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:", "or max_tokens < 1:"),
    ("A51 the effort is not checked", A, "if effort not in EFFORTS:", "if False:"),
    ("A52 the model name is not checked", A, '        check_model_request({"model": model}, POLICY)        # raises RequestPolicyViolation for an odd name\n', "        pass\n"),
    ("A54 an empty stored reply is sent", C, "or not blocks or not all(", "or not all("),
    ("A53 a client without messages.create is accepted", A, 'if not callable(getattr(getattr(client, "messages", None), "create", None)):', "if False:"),
]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    only = set(sys.argv[1:])
    files = sorted({SRC / m[1] for m in M})
    before = {f: digest(f) for f in files}
    results = []
    for label, rel, old, new in M:
        if only and label.split()[0] not in only:
            continue
        path = SRC / rel
        original = path.read_bytes()
        text = original.decode("utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"                  # a Windows checkout has CRLF: the patterns are written with LF
        old, new = old.replace("\n", eol), new.replace("\n", eol)
        if text.count(old) != 1:
            print(f"{label}: SKIPPED (pattern occurs {text.count(old)} times)", flush=True)
            results.append("SKIPPED")
            continue
        try:
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            proc = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-x", "--no-header", "-p", "no:cacheprovider"],
                                  cwd=ROOT, capture_output=True, text=True, timeout=900)
            tail = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1:]
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            print(f"{label}: {verdict} | {tail}", flush=True)
            results.append(verdict.split()[0])
        finally:
            path.write_bytes(original)
    after = {f: digest(f) for f in files}
    print("restored byte-for-byte:", before == after, flush=True)
    print("summary:", {v: results.count(v) for v in sorted(set(results))}, flush=True)


main()
