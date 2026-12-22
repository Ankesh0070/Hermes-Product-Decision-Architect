"""Mutation checks: switch one defence off at a time and confirm the package's own tests notice.

A test suite that passes proves little if it would also pass with the defence removed. This script removes one defence at a
time (a line is changed in `src/hermes_agent`), runs the tests, and expects them to FAIL. A mutation that is not noticed
("SURVIVED") is a hole in the tests, not a pass.

    cd agent
    python tools/mutation_check.py            # all
    python tools/mutation_check.py M3 M4      # some

SAFETY: it edits files under src/hermes_agent in place and restores each one in a `finally` block, then compares hashes. Run it on a
clean checkout, with nothing else running tests, and do not interrupt it with kill -9. If it is interrupted, `git checkout
src` restores the sources. It is a development tool: it is not run by CI and not shipped in the wheel.
"""
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "hermes_agent"
ALL = ["tests"]

L = "loop.py"
M = [
    ("M1 refused calls are not counted", L, '                    st.denials += 1\n', '                    pass\n', ALL),
    ("M2 the repeat limit is off by one", L, "if st.seen[sig] > lim.max_repeat:", "if st.seen[sig] >= lim.max_repeat:", ALL),
    ("M3 repeated calls are not detected", L, 'return self._finish(st, Stop.LOOP, "repeated_call", cid, pid)', "pass", ALL),
    ("M4 tool results are not wrapped as untrusted data", L, "content = envelope.render(body)", "content = json.dumps(body)", ALL),
    ("M5 the model is told why a call was refused", L, '"error": DENIED_TEXT}', '"error": DENIED_TEXT + " (unknown_tool)"}', ALL),
    ("M6 a tool name chosen by the model is echoed back", L, 'known = name if name in self.runner.registry.names else "(unknown)"', "known = name", ALL),
    ("M7 the task is not screened", L, "if found.instruction_like or found.incomplete:", "if False:", ALL),
    ("M8 secrets in the task are not removed", L, "return redaction.redact_secrets(screening.strip_invisible(task), business_text=True, profile=self.profile), \"\"",
     "return screening.strip_invisible(task), \"\"", ALL),
    ("M9 the final answer skips the output guard", L, "clean, notes = self.guard.inspect(text)", "clean, notes = text, []", ALL),
    ("M10 the step limit is not enforced", L, '((Stop.BUDGET, "steps") if st.steps >= lim.max_steps else None)', "None", ALL),
    ("M11 the tool-call limit is not enforced", L, '((Stop.BUDGET, "tool_calls") if st.calls >= lim.max_tool_calls else None)', "None", ALL),
    ("M12 the calls-per-reply limit is not enforced", L, "if len(calls) > lim.max_calls_per_turn:", "if False:", ALL),
    ("M13 the wall clock is not enforced", L, "if self.clock() - st.start > self.limits.max_seconds:", "if False:", ALL),
    ("M14 the text volume is not enforced", L, "if st.chars > self.limits.max_chars:", "if False:", ALL),
    ("M15 cancelling does nothing", L, "if cancel():", "if False:", ALL),
    ("M16 a failing cancel check does not stop the run", L, 'return Stop.CANCELLED, "cancel_check_failed"', "return None", ALL),
    ("M17 tools the caller may not use are shown to the model", L, "            if not allowed:\n                continue\n", "            if False:\n                continue\n", ALL),
    ("M18 a directory root is shown to the model", L, "                params[pname] = entry\n", "                params[pname] = {**entry, \"root\": spec.root}\n", ALL),
    ("M19 a runner bug does not end the run", L, 'return self._finish(st, Stop.ERROR, "tool_failed", cid, pid)', "continue", ALL),
    ("M20 a model failure does not end the run", L, 'return self._finish(st, Stop.ERROR, "model_failed", cid, pid)', "continue", ALL),
    ("M21 a reply of the wrong shape is accepted", L, "if not isinstance(turn, Turn) or not isinstance(turn.text, str) or not isinstance(turn.tool_calls, tuple):", "if False:", ALL),
    ("M22 an empty final answer is accepted", L, "if not calls and not turn.text.strip():", "if False:", ALL),
    ("M23 a stopped run is not recorded", L, "        self._event(AGENT_STOPPED, cid, pid, stop=stop, reason=detail, steps=st.steps, tool_calls=st.calls)\n", "        pass\n", ALL),
    ("M24 the answer limit of the agent is not applied", L, "dataclasses.replace(self.profile, default_field_limit=limits.max_answer_chars)", "dataclasses.replace(self.profile)", ALL),
    ("M25 tool results do not count towards the volume", L, "                st.chars += len(content)\n", "                pass\n", ALL),
    ("M26 the model's note beside a call is not capped", L, "text[:MAX_NOTE_CHARS]", "text", ALL),
    ("M27 the run's correlation id is not passed to the tool runner", L, "correlation_id=cid)\n                except ToolDenied:", "correlation_id=\"\")\n                except ToolDenied:", ALL),
    ("M28 a withheld tool result is traced as ok", L, 'outcome = "withheld" if result.withheld else ("flagged" if result.flagged else "ok")', 'outcome = "ok"', ALL),
    ("M29 limits are not range-checked", "types.py", "if not (0 < value <= ceiling):", "if False:", ALL),
    ("M30 a boolean is accepted as a limit", "types.py", "if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):", "if not isinstance(value, int if whole else (int, float)):", ALL),
    ("M31 every tool call gets the same number", L, 'call_id = f"call_{st.calls}"', 'call_id = "call_1"', ALL),
    ("M32 a NaN limit is accepted (the old two-comparison check)", "types.py", "if not (0 < value <= ceiling):", "if value <= 0 or value > ceiling:", ALL),
]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    only = set(sys.argv[1:])
    files = sorted({SRC / m[1] for m in M})
    before = {f: digest(f) for f in files}
    results = []
    for label, rel, old, new, tests in M:
        if only and label.split()[0] not in only:
            continue
        path = SRC / rel
        original = path.read_bytes()
        text = original.decode("utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"                  # a Windows checkout has CRLF: the patterns are written with LF
        old, new = old.replace("\n", eol), new.replace("\n", eol)
        if text.count(old) != 1:
            print(f"{label}: SKIPPED (pattern occurs {text.count(old)} times)", flush=True)
            results.append((label, "SKIPPED"))
            continue
        try:
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            proc = subprocess.run([sys.executable, "-m", "pytest", *tests, "-q", "-x", "--no-header", "-p", "no:cacheprovider"],
                                  cwd=ROOT, capture_output=True, text=True, timeout=900)
            tail = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1:]
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            print(f"{label}: {verdict} | {tail}", flush=True)
            results.append((label, verdict.split()[0]))
        finally:
            path.write_bytes(original)
    after = {f: digest(f) for f in files}
    print("restored byte-for-byte:", before == after, flush=True)
    counts = {}
    for _l, v in results:
        counts[v] = counts.get(v, 0) + 1
    print("summary:", counts, flush=True)


main()
