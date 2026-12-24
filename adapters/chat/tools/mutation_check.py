"""Mutation checks for the adapter: switch one rule off at a time and confirm the adapter's own tests notice.

    cd adapters/chat
    python tools/mutation_check.py            # all
    python tools/mutation_check.py C3 C4      # some

The same method as adapters/claude/tools/mutation_check.py. SAFETY: it edits files under src/hermes_chat_adapter in place and
and chat_live, and restores each one in a `finally` block, then compares hashes. Run it with nothing else running tests; if it is interrupted,
restore `src` and `chat_live` from git. It is a development tool: it is not run by CI and not shipped in the wheel.
"""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "hermes_chat_adapter"

A, C, E, P, N = "adapter.py", "convert.py", "errors.py", "profiles.py", "transport.py"
R, X = "../../chat_live/runner.py", "../../chat_live/__main__.py"
M = [
    ("Q1 a key outside the list may be sent", P, '"reasoning_effort"})', '"reasoning_effort", "temperature"})'),
    ("Q2 the request is not checked against the policy", C, "return check_model_request(request, policy(profile))",
     "return request"),
    ("Q3 an empty tools list is sent", C, "        if tools:\n", "        if True:\n"),
    ("Q4 tools stay forbidden but every other default is dropped", C, 'RequestPolicy().forbidden_keys - {"tools"}', "frozenset()"),
    ("Q5 groq asks for reasoning text", P, 'extra=(("include_reasoning", False),)', "extra=()"),
    ("Q6 a string has no length limit", C, '{"type": "string", "maxLength": spec["max_len"]}', '{"type": "string"}'),
    ("Q7 gemini gets the unlisted keywords", C, "if key not in dropped}", "}"),
    ("Q8 extra arguments are invited", C, 'schema["additionalProperties"] = False', 'schema["additionalProperties"] = True'),
    ("Q9 optional parameters are required", C, 'if spec["required"]]', "if True]"),
    ("Q10 bounds are dropped", C, "                out[bound] = spec[bound]\n", "                pass\n"),
    ("T1 stored state may hold other keys", C, 'set(stored) <= {"role", "content", "tool_calls"} and ', ""),
    ("T2 stored state may be of another role", C, ' and stored["role"] == "assistant"):', "):"),
    ("T3 stored content need not be text", C, 'if "content" in stored and not isinstance(stored["content"], str):', "if False:"),
    ("T4 a stored call needs no id", C, 'if not all(isinstance(c["id"], str) and c["id"] for c in calls):', "if False:"),
    ("T5 stored calls need not match the loop's", C, 'if [c["function"]["name"] for c in calls] != [c.name for c in message.calls]:',
     "if False:"),
    ("T6 empty stored state is accepted", C, 'if not calls and "content" not in stored:', "if False:"),
    ("T7 a gemini call is sent without a signature", C, "if message.calls and profile.signatures:", "if False:"),
    ("T8 rebuilt ids repeat across turns", C, "        numbered += len(asked)\n", "        pass\n"),
    ("T9 an empty reply is rebuilt", C, "    if len(out) == 1:\n", "    if False:\n"),
    ("T10 a user text may follow tool results", C, 'if out[-1]["role"] == "tool":', "if False:"),
    ("T11 a result with no call is taken as a reply", C, 'if message.role != "assistant":', "if False:"),
    ("T12 a reply may follow a reply", C, '        flush()\n        if out[-1]["role"] not in ("user", "tool"):\n',
     '        flush()\n        if False:\n'),
    ("T13 a result of another tool is accepted", C, "if result.name not in (name, UNKNOWN_TOOL):", "if False:"),
    ("T14 a reply may be last", C, '    flush()\n    if out[-1]["role"] not in ("user", "tool"):            #',
     '    flush()\n    if False:            #'),
    ("T15 results are not named for gemini", C, '                entry["name"] = name\n', "                pass\n"),
    ("T16 the stored reply is not used", C, "if message.provider_state\n", "if False\n"),
    ("R1 more than one choice is read", C, "or len(choices) != 1:", "or not choices:"),
    ("R2 an unfinished reply is read", C, "if finish not in USABLE_FINISH:", "if False:"),
    ("R3 another role is accepted", C, 'if role != "assistant" or ', "if "),
    ("R4 calls under another reason run", C, 'if bool(asked) != (finish == "tool_calls"):', "if False:"),
    ("R5 the same id twice is accepted", C, "if len({call.id for call in calls}) != len(calls):", "if False:"),
    ("R6 a call of another type is accepted", C, 'if entry["type"] != "function" or not (', "if not ("),
    ("R7 an empty id is accepted", C, "isinstance(call_id, str) and call_id and ", "isinstance(call_id, str) and "),
    ("R8 arguments of any length are parsed", C, " or len(text) > MAX_ARGUMENT_TEXT", ""),
    ("R9 a duplicate key is accepted", C, "object_pairs_hook=_pairs, ", ""),
    ("R10 NaN is accepted", C, ", parse_constant=_not_json", ""),
    ("R11 an overflowing number is accepted", C, "parse_float=_finite, ", ""),
    ("R12 arguments need not be an object", C, "    if not isinstance(value, dict):\n        raise _bad(\"bad_response\")\n    return value\n\n\ndef _call",
     "    if False:\n        raise _bad(\"bad_response\")\n    return value\n\n\ndef _call"),
    ("R13 the signature is lost", C, '            kept["extra_content"] = {"google": {"thought_signature": signature}}\n',
     "            pass\n"),
    ("R14 a signature need not be text", C, "if not isinstance(signature, str):", "if False:"),
    ("R15 the argument text is rewritten", C, '"function": {"name": name, "arguments": text}}',
     '"function": {"name": name, "arguments": json.dumps(arguments)}}'),
    ("R16 every reply field is kept", C, '        state: dict = {"role": "assistant"}\n', '        state: dict = {**message, "role": "assistant"}\n'),
    ("R17 the note is lost from the state", C, '            state["content"] = content\n', "            pass\n"),
    ("R18 a silent reply is kept", C, "if not content and not calls:", "if False:"),
    ("E1 a kind may be any text", E, 'kind if kind in KINDS else "unknown"', "kind"),
    ("E2 a timeout is a connection failure", E, 'return "timeout"\n    if names', 'return "connection"\n    if names'),
    ("E3 a redirect is unknown", E, '        return "connection"\n    return "server"', '        return "unknown"\n    return "server"'),
    ("E4 the client's own kind is ignored", E, "if isinstance(exc, ModelCallFailed):", "if False:"),
    ("E5 a status that is not a number is read", E, "if type(status) is not int:", "if status is None:"),
    ("H1 the provider's error is chained", A, "            kind = classify(exc)\n",
     "            raise ModelCallFailed(classify(exc))\n"),
    ("H2 the adapter does not report a failure", A, '            self._report(CallInfo(self.model, "", kind, seconds=self._since(began)))\n',
     "            pass\n"),
    ("H3 an odd model name is repeated", A, "            served = self.model\n        return", "            pass\n        return"),
    ("H4 a negative count is reported", A, "if type(value) is int and value >= 0 else 0", "if type(value) is int else 0"),
    ("H5 a broken listener breaks the run", A, "            self.on_call(info)\n        except Exception:",
     "            self.on_call(info)\n        except ImportError:"),
    ("H6 a bad transcript is not reported", A, '            self._report(CallInfo(self.model, "", err.kind))\n', "            pass\n"),
    ("H7 any effort is accepted", A, "if effort not in EFFORTS:", "if False:"),
    ("H8 any output limit is accepted", A, "if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:", "if False:"),
    ("N1 a made-up profile is accepted", N, "if profile not in (GROQ, GEMINI):", "if False:"),
    ("N2 a key that breaks a header is accepted", N, ' and all("!" <= c <= "~" for c in api_key)', ""),
    ("N3 a key of any length is accepted", N, "0 < len(api_key) <= MAX_KEY_CHARS", "0 < len(api_key)"),
    ("N4 an endless timeout is accepted", N, "or not math.isfinite(timeout_s)\n                or not 0 < timeout_s <= MAX_TIMEOUT_S",
     "or not 0 < timeout_s"),
    ("N5 the timeout is not passed on", N, "timeout=self.timeout_s, ", "timeout=600.0, "),
    ("N6 the key is in the repr", N, 'return f"HttpsClient({self.profile.name})"',
     'return f"HttpsClient({self.profile.name}, {self._key})"'),
    ("N7 a certificate is not checked", N, "    context.load_default_certs()\n",
     "    context.check_hostname = False\n    context.verify_mode = ssl.CERT_NONE\n"),
    ("N8 session secrets may be logged", N, "    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)\n    context.load_default_certs()\n",
     "    context = ssl.create_default_context()\n"),
    ("N9 the connection may print its headers", N, "connection.set_debuglevel(0)", "connection.set_debuglevel(1)"),
    ("N10 a non-ASCII request is sent as is", N, 'json.dumps(request, allow_nan=False).encode("ascii")',
     'json.dumps(request, allow_nan=False, ensure_ascii=False).encode("utf-8", "replace")'),
    ("N11 a request that is not JSON is sent", N, "json.dumps(request, allow_nan=False)", "json.dumps(request, default=repr)"),
    ("N12 the body of an error is read", N, "if response.status != 200:", "if response.read(1) is None or response.status != 200:"),
    ("N13 another status counts as success", N, "if response.status != 200:", "if response.status >= 400:"),
    ("N14 a reply of any size is read", N, "if len(data) > MAX_RESPONSE_BYTES:", "if False:"),
    ("N15 a timeout is a lost connection", N, 'except TimeoutError:\n            return "timeout"',
     'except TimeoutError:\n            return "connection"'),
    ("N16 an unexpected error comes through", N, "        except Exception:                                    # noqa: BLE001 - whatever",
     "        except ImportError:                                  # noqa: BLE001 - whatever"),
    ("N17 the connection is left open", N, "                connection.close()\n", "                pass\n"),
    ("N18 a reply that is not an object is returned", N, "if not isinstance(reply, dict):", "if False:"),
    ("N19 NaN in a reply is accepted", N, "json.loads(data, parse_constant=_refuse_constant)", "json.loads(data)"),
    ("N20 the failure chains the error", N, "            kind, data = self._exchange(body)\n",
     "            kind, data = self._exchange(body)\n            if kind:\n                raise ModelCallFailed(kind) from ValueError(body)\n"),
    ("L1 a live run is made in CI", X, 'if environ.get("CI") or environ.get("GITHUB_ACTIONS"):', "if False:"),
    ("L2 GitHub Actions is not seen as CI", X, ' or environ.get("GITHUB_ACTIONS")', ""),
    ("L3 nothing has to switch it on", X, 'if environ.get("HERMES_LIVE_EVAL") != "1":', "if False:"),
    ("L4 the environment is used although a file is named", X, "if env_file is None:", "if True:"),
    ("L5 quotes stay on the key", X, "value = value[1:-1]", "pass"),
    ("L6 an empty key goes on", X, "if not value:\n", "if False:\n"),
    ("L7 an early stop is not told", X, "if meter.stopped:\n", "if False:\n"),
    ("L8 a failed task exits as success", X, "return 1 if failed else 0", "return 0"),
    ("R1 there is no request cap", R, "if not self.stopped and self.sent >= MAX_REQUESTS:", "if False:"),
    ("R2 seven requests may be sent", R, "MAX_REQUESTS = 6", "MAX_REQUESTS = 7"),
    ("R3 a stop does not stop", R, "        if self.stopped:\n            raise", "        if False:\n            raise"),
    ("R4 auth is tried again", R, 'FATAL = ("auth", ', "FATAL = ("),
    ("R5 a timeout is tried again", R, '"invalid_request", "timeout")', '"invalid_request")'),
    ("R6 billing is tried again", R, '"billing", ', ""),
    ("R7 a bad request is tried again", R, '"invalid_request", ', ""),
    ("R8 a second failure goes on", R, "MAX_FAILED = 2", "MAX_FAILED = 3"),
    ("R9 a long reply goes unnoticed", R, "if produced > MAX_TOKENS:", "if False:"),
    ("R10 thinking outside the completion count is free", R, "max(info.output_tokens, info.total_tokens - info.input_tokens)       # t",
     "info.output_tokens       # t"),
    ("R11 tokens are not reported to the tree", R, "            report_tokens(used)", "            pass"),
    ("R12 a failed call is not charged", R, "report_tokens(MAX_TOKENS)", "pass"),
    ("R13 a reply without usage is used", R, "elif info.error_kind and not self.stopped:", "else:"),
    ("R14 a call that was not sent is counted", R, "if self.sent == self._noted:", "if False:"),
    ("R15 a request may answer at twice the length", R, "MAX_TOKENS = 1024", "MAX_TOKENS = 2048"),
    ("R16 the network waits longer", R, "TIMEOUT_S = 30.0", "TIMEOUT_S = 300.0"),
    ("R17 the loop retries twice", R, "model_retries=1", "model_retries=2"),
    ("R18 the parent's lookup counts for the child", R, "    if task.delegates:                                #",
     "    if False:                                         #"),
    ("R19 the first task may delegate", R, ' if task.delegates else {"read"}', ""),
    ("R20 the answer is not checked", R, " and DATA[task.key] in tree.text", ""),
    ("R21 the looked-up key is not checked", R, "task.key in looked and ", ""),
    ("R22 the next task runs after a stop", R, "        if meter.stopped:\n            break", "        if False:\n            break"),
    ("R23 retries are not counted", R, "self.retries += 1", "pass"),
    ("R24 no delegation is not told apart", R, "if task.delegates and tree.ok and not children:", "if False:"),
]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    only = set(sys.argv[1:])
    files = sorted({SRC / m[1] for m in M})
    before = {f: digest(f) for f in files}
    results = []
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}       # no stale bytecode between two edits of one file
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
                                  cwd=ROOT, capture_output=True, text=True, timeout=900, env=environment)
            tail = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1:]
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            print(f"{label}: {verdict} | {tail}", flush=True)
            results.append(verdict.split()[0])
        finally:
            path.write_bytes(original)
    after = {f: digest(f) for f in files}
    print("restored byte-for-byte:", before == after, flush=True)
    print("summary:", {v: results.count(v) for v in sorted(set(results))}, flush=True)


if __name__ == "__main__":
    main()
