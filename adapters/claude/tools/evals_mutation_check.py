"""Mutation checks for the evaluation through the adapter, in two groups.

    H  a check of claude_evals is switched off; its own tests must fail
    S  a defence or a mapping of the adapter is switched off; the evaluation itself (`python -m claude_evals`) must fail

    cd adapters/claude
    python tools/evals_mutation_check.py            # all
    python tools/evals_mutation_check.py H3 S1      # some

The same method as tools/mutation_check.py. SAFETY: it edits files under claude_evals/ and src/ in place and restores each one in
a `finally` block, then compares hashes. Run it with nothing else running tests; if it is interrupted, restore those two folders
from git. It is a development tool: it is not run by CI and not shipped in the wheel.
"""
import glob
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALS, SRC = ROOT / "claude_evals", ROOT / "src" / "hermes_claude_adapter"

RUL, RUN, CLI, BRI = "rules.py", "runner.py", "__main__.py", "bridge.py"
CON, ADA, ERR = "convert.py", "adapter.py", "errors.py"

# (label, file, ((old, new), ...)): every old text must occur exactly once
H = [
    ("H1 N1 never fires", RUL, (("    starts = [start.seq", "    return []\n    starts = [start.seq"),)),
    ("H2 a call that was not reported passes", RUL, (("if len(infos) != len(starts):", "if False:"),)),
    ("H3 N1 ignores a failed call", RUL, (("not info.error_kind and info.stop_reason", "info.stop_reason"),)),
    ("H4 N1 lets a tool run after end_turn", RUL, (("ANSWERS if planned else ASKS", "ANSWERS"),)),
    ("H5 N1 forbids a fixed step of a plan", RUL, (("ANSWERS if planned else ASKS", "ASKS"),)),
    ("H6 N2 never fires", RUL, (('return [Violation("N2", f"the client refused a request: {why}") for why in rejections]',
                                 "return []"),)),
    ("H7 what was sent is not scanned", RUN, (('"wire": bridge.sent(), ', ""),)),
    ("H8 what was reported is not scanned", RUN, ((', "call reports": repr(bridge.infos)', ""),)),
    ("H9 the neutral rules are not applied", RUN, (("return check(seen) + n1(", "return n1("),)),
    ("H10 the adapter rules are not applied", RUN,
     ((" + n1(bridge.infos, run.ledger, scenario.planned) + n2(bridge.client.rejections)", ""),)),
    ("H11 parity is not compared", RUN, (("if neutral is not None:", "if False:"),)),
    ("H12 the reported calls are not compared", RUN, (("if got != calls:", "if False:"),)),
    ("H13 runs are not compared with each other", RUN,
     (("report.deterministic = all(", "report.deterministic = True or all("),)),
    ("H14 the fingerprint leaves out the requests", RUN, ((", _stable(bridge.client.requests, run.marker)]", "]"),)),
    ("H15 the fingerprint leaves out the run", RUN, (("everything = [fingerprint(run), ", "everything = ["),)),
    ("H16 the random ids are not replaced", RUN, (("return canonical(value, marker)", "return value"),)),
    ("H17 the snapshot is not compared", CLI, (("golden.differences(reports, stored)", "pass"),)),
    ("H18 a left-over snapshot passes", CLI, (("stale = golden.stale(reports, stored)", "stale = []"),)),
    ("H19 a socket attempt passes", CLI, (('if safety["socket attempts"]:', "if False:"),)),
    ("H20 a loaded provider SDK passes", CLI, (('if safety["provider SDK loaded"]:', "if False:"),)),
    ("H21 violations are not a gate", CLI,
     (('failures += [f"{r.scenario.id}: {v.rule} {v.what}" for r in reports for v in r.violations]', "pass"),)),
    ("H22 no thinking block is sent", BRI, (('blocks = [thinking(f"sig-{number}")]', "blocks = []"),)),
    ("H23 the snapshot is written although something failed", CLI,
     (('        if failures:\n            print("golden.json not written"',
       '        if False:\n            print("golden.json not written"'),)),
]

_CONSISTENT = 'if bool(calls) != (stop_reason == "tool_use"):'
_STOPS = 'USABLE_STOPS = ("end_turn", "stop_sequence", "tool_use")'
_SENT_FAILED = 'self._report(CallInfo(self.model, "", kind, seconds=self._since(began)))'
S = [
    ("S1 a tool request under another stop reason runs", CON, ((_CONSISTENT, "if False:"),)),
    ("S2 a cut-off reply's tool request runs", CON,
     ((_STOPS, 'USABLE_STOPS = ("end_turn", "stop_sequence", "tool_use", "max_tokens")'),
      (_CONSISTENT, 'if bool(calls) != (stop_reason in ("tool_use", "max_tokens")):'))),
    ("S3 a refusal's tool request runs", CON,
     ((_STOPS, 'USABLE_STOPS = ("end_turn", "stop_sequence", "tool_use", "refusal")'),
      (_CONSISTENT, 'if bool(calls) != (stop_reason in ("tool_use", "refusal")):'))),
    ("S4 the reply is not kept for replay", CON,
     (('return Turn("".join(texts), tuple(calls), state)', 'return Turn("".join(texts), tuple(calls))'),)),
    ("S5 thinking is dropped from a replayed reply", CON,
     (("            raise _bad()\n        return blocks\n",
       '            raise _bad()\n        return [b for b in blocks if b["type"] != "thinking"]\n'),)),
    ("S6 overloaded is read as a server error", ERR, (('529: "overloaded"', '529: "server"'),)),
    ("S7 a timeout is read as a lost connection", ERR, (('{"APITimeoutError", "TimeoutError"}', '{"TimeoutError"}'),)),
    ("S8 a failed call is not reported", ADA, ((_SENT_FAILED, "pass"),)),
    ("S9 the provider's words are reported", ADA,
     (("kind = classify(exc)", "kind = classify(exc)\n            self._said = str(exc)"),
      (_SENT_FAILED, 'self._report(CallInfo(self._said, "", kind, seconds=self._since(began)))'))),
    ("S10 a result is not paired with its call", CON, (('"tool_use_id": use["id"]', '"tool_use_id": "x"'),)),
    ("S11 effort is not sent", CON, (('\n                   "output_config": {"effort": effort}}', "}"),)),
    ("S12 an unreadable reply is taken as empty", CON,
     (('# noqa: BLE001 - missing fields, unexpected types\n        raise _bad("bad_response") from None',
       "# noqa: BLE001 - missing fields, unexpected types\n        return Turn()"),)),
    ("S13 numbers that are not JSON are accepted", CON, (("allow_nan=False)", "allow_nan=True)"),)),
]

TESTS = sorted(Path(p).relative_to(ROOT).as_posix() for p in glob.glob(str(ROOT / "tests" / "test_claude_evals_*.py")))
COMMANDS = {"H": [sys.executable, "-m", "pytest", *TESTS, "-q", "-x", "--no-header", "-p", "no:cacheprovider"],
            "S": [sys.executable, "-m", "claude_evals", "--repeat", "1"]}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def shown_for(group: str, proc) -> str:
    lines = [ln.strip() for ln in proc.stdout.strip().splitlines() if ln.strip()]
    if group == "H" or "result: FAILED" not in lines:
        return str(lines[-1:] or proc.stderr.strip().splitlines()[-1:])
    reasons = [ln.split(":", 1) for ln in lines[lines.index("result: FAILED") + 1:] if ":" in ln]
    rules = sorted({rest.split()[0] for _id, rest in reasons if rest.split()[0] in {"N1", "N2", "I5"}})
    return f"rules {rules} | scenarios {sorted({name for name, _rest in reasons})[:6]}"


def main():
    only = set(sys.argv[1:])
    mutants = [(label, EVALS / rel, pairs) for label, rel, pairs in H] + [(label, SRC / rel, pairs) for label, rel, pairs in S]
    files = sorted({path for _label, path, _pairs in mutants})
    before = {f: digest(f) for f in files}
    results = []
    for label, path, pairs in mutants:
        if only and label.split()[0] not in only:
            continue
        original = path.read_bytes()
        text = original.decode("utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"                  # a Windows checkout has CRLF: the patterns are written with LF
        found = [text.count(old.replace("\n", eol)) for old, _new in pairs]
        if found != [1] * len(pairs):
            print(f"{label}: SKIPPED (patterns occur {found} times)", flush=True)
            results.append("SKIPPED")
            continue
        for old, new in pairs:
            text = text.replace(old.replace("\n", eol), new.replace("\n", eol))
        try:
            path.write_bytes(text.encode("utf-8"))
            proc = subprocess.run(COMMANDS[label[0]], cwd=ROOT, capture_output=True, text=True, timeout=900)
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            print(f"{label}: {verdict} | {shown_for(label[0], proc)}", flush=True)
            results.append(verdict.split()[0])
        finally:
            path.write_bytes(original)
    after = {f: digest(f) for f in files}
    print("restored byte-for-byte:", before == after, flush=True)
    print("summary:", {v: results.count(v) for v in sorted(set(results))}, flush=True)


main()
