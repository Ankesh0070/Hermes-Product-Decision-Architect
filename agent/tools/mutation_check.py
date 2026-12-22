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
P = "plan.py"
G = "planner.py"
A = "approval.py"
M = [
    ("M1 refused calls are not counted", L, '            st.denials += 1\n', '            pass\n', ALL),
    ("M2 the repeat limit is off by one", L, "if st.seen[sig] > lim.max_repeat:", "if st.seen[sig] >= lim.max_repeat:", ALL),
    ("M3 repeated calls are not detected", L, 'return (Stop.LOOP, "repeated_call"), None, "", ""', "pass", ALL),
    ("M4 tool results are not wrapped as untrusted data", L, "content = envelope.render(body)", "content = json.dumps(body)", ALL),
    ("M5 the model is told why a call was refused", L, '"error": DENIED_TEXT}', '"error": DENIED_TEXT + " (unknown_tool)"}', ALL),
    ("M6 a tool name chosen by the model is echoed back", L, 'known = name if name in self.runner.registry.names else "(unknown)"', "known = name", ALL),
    ("M7 the task is not screened", L, "if found.instruction_like or found.incomplete:", "if False:", ALL),
    ("M8 secrets in the task are not removed", L, "return redaction.redact_secrets(screening.strip_invisible(task), business_text=True, profile=self.profile), \"\"",
     "return screening.strip_invisible(task), \"\"", ALL),
    ("M9 the final answer skips the output guard", L, "clean, notes = self.guard.inspect(text)", "clean, notes = text, []", ALL),
    ("M10 the step limit is not enforced", L, '((Stop.BUDGET, "steps") if st.steps >= self.limits.max_steps else None)', "None", ALL),
    ("M11 the tool-call limit is not enforced", L, '((Stop.BUDGET, "tool_calls") if st.calls >= lim.max_tool_calls else None)', "None", ALL),
    ("M12 the calls-per-reply limit is not enforced", L, "if len(calls) > self.limits.max_calls_per_turn:", "if False:", ALL),
    ("M13 the wall clock is not enforced", L, "if self.clock() - st.start > self.limits.max_seconds:", "if False:", ALL),
    ("M14 the text volume is not enforced", L, "if st.chars > self.limits.max_chars:", "if False:", ALL),
    ("M15 cancelling does nothing", L, "if cancel():", "if False:", ALL),
    ("M16 a failing cancel check does not stop the run", L, 'return Stop.CANCELLED, "cancel_check_failed"', "return None", ALL),
    ("M17 tools the caller may not use are shown to the model", L, "            if not allowed:\n                continue\n", "            if False:\n                continue\n", ALL),
    ("M18 a directory root is shown to the model", L, "                params[pname] = entry\n", "                params[pname] = {**entry, \"root\": spec.root}\n", ALL),
    ("M19 a runner bug does not end the run", L, 'return (Stop.ERROR, "tool_failed"), None, "", ""', 'return None, Message("tool", "", call_id, known), "ok", ""', ALL),
    ("M20 a model failure does not end the run", L, 'return (Stop.ERROR, "model_failed"), "", [], began', 'return None, "model failed", [], began', ALL),
    ("M21 a reply of the wrong shape is accepted", L, "if not isinstance(turn, Turn) or not isinstance(turn.text, str) or not isinstance(turn.tool_calls, tuple):", "if False:", ALL),
    ("M22 an empty final answer is accepted", L, "if not calls and not turn.text.strip():", "if False:", ALL),
    ("M23 a stopped run is not recorded", L, "        self._event(AGENT_STOPPED, cid, pid, stop=stop, reason=detail, steps=st.steps, tool_calls=st.calls)\n", "        pass\n", ALL),
    ("M24 the answer limit of the agent is not applied", L, "dataclasses.replace(self.profile, default_field_limit=limits.max_answer_chars)", "dataclasses.replace(self.profile)", ALL),
    ("M25 tool results do not count towards the volume", L, "        st.chars += len(content)\n", "        pass\n", ALL),
    ("M26 the model's note beside a call is not capped", L, "text[:MAX_NOTE_CHARS]", "text", ALL),
    ("M27 the run's correlation id is not passed to the tool runner", L, "correlation_id=cid)\n        except ToolDenied:", "correlation_id=\"\")\n        except ToolDenied:", ALL),
    ("M28 a withheld tool result is traced as ok", L, 'outcome = "withheld" if result.withheld else ("flagged" if result.flagged else "ok")', 'outcome = "ok"', ALL),
    ("M29 limits are not range-checked", "types.py", "if not (0 < value <= ceiling):", "if False:", ALL),
    ("M30 a boolean is accepted as a limit", "types.py", "if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):", "if not isinstance(value, int if whole else (int, float)):", ALL),
    ("M31 every tool call gets the same number", L, 'call_id = f"call_{st.calls}"', 'call_id = "call_1"', ALL),
    ("M32 a NaN limit is accepted (the old two-comparison check)", "types.py", "if not (0 < value <= ceiling):", "if value <= 0 or value > ceiling:", ALL),
    # ------------------------------------------------------------------------------------------------ planned runs
    ("M33 the step allow-list is not applied", L, "if allowed is not None and name not in allowed:", "if False:", ALL),
    ("M34 duplicate JSON keys are accepted", P, "if len(out) != len(pairs):", "if False:", ALL),
    ("M35 NaN and Infinity are accepted in a plan", P, 'def _no_constant(_name: str):\n    raise PlanError("not_json")', 'def _no_constant(_name: str):\n    return 0', ALL),
    ("M36 an overflowing number is accepted", P, "if not math.isfinite(value):", "if False:", ALL),
    ("M37 the plan's size is not limited", P, "if len(text) > max_chars:", "if False:", ALL),
    ("M38 the plan's depth is not limited", P, "            if depth > MAX_DEPTH:\n", "            if False:\n", ALL),
    ("M39 unknown keys in a step are accepted", P, '_check(set(raw) <= _COMMON | _KEYS[kind], "unknown_key")', "pass", ALL),
    ("M40 unknown keys at the top are accepted", P, '_check(set(document) <= {"version", "goal", "steps"}, "unknown_key")\n    _check(set(document) == {"version", "goal", "steps"}, "bad_shape")', "pass", ALL),
    ("M41 an unauthorised tool can be planned", P, '_check(name in usable, "tool_not_authorised")', "pass", ALL),
    ("M42 a risky tool can sit in a tool step", P, '_check(name not in gated, "needs_fixed_call")', "pass", ALL),
    ("M43 a declared budget is taken as given", P, "min(declared, limits.max_step_calls)", "declared", ALL),
    ("M44 the number of steps is not limited", P, '_check(len(raw) <= limits.max_plan_steps, "too_many_steps")', "pass", ALL),
    ("M45 duplicate step ids are accepted", P, '_check(len({s.id for s in steps}) == len(steps), "duplicate_id")', "pass", ALL),
    ("M46 a step may depend on itself", P, '_check(s.id not in s.depends_on, "self_dependency")', "pass", ALL),
    ("M47 steps run in declared order", P, "    order = _ordered(steps)\n", "    order = steps\n", ALL),
    ("M48 a secret in a plan is accepted", P, '_check(not redaction.contains_secret(text, business_text=True, profile=profile), "secret_in_plan")', "pass", ALL),
    ("M49 invisible characters in a plan are accepted", P, '_check(screening.strip_invisible(text) == text, "text_flagged")', "pass", ALL),
    ("M50 plan text is not screened", P, '_check(not (found.instruction_like or found.incomplete), "text_flagged")', "pass", ALL),
    ("M51 plan text is not screened as a whole", P, 'for text in texts + [" ".join(texts)]:', "for text in texts:", ALL),
    ("M52 the fingerprint ignores the arguments", P, '"call": [s.call_name, s.call_arguments]', '"call": [s.call_name]', ALL),
    ("M53 any truthy answer is approval", G, "answer = self.approver(principal, request) is True", "answer = bool(self.approver(principal, request))", ALL),
    ("M54 a failing approver approves", G, "                answer = False\n", "                answer = True\n", ALL),
    ("M55 nothing needs approval", A, "return permission not in self.auto_permissions", "return False", ALL),
    ("M56 the approval is not asked for", G, "        if self.policy.needs_approval(permission):\n", "        if False:\n", ALL),
    ("M57 the approver can alter the arguments", G, "MappingProxyType(step.arguments()))", "step.arguments())", ALL),
    ("M58 authorisation is not asked again at the step", G, "if not all(self._may_use(principal, name) for name in needed):", "if False:", ALL),
    ("M59 a failed dependency does not skip", G, "if any(dep not in results for dep in step.depends_on):", "if False:", ALL),
    ("M60 a step sees every earlier result", G, '"inputs": {dep: results[dep] for dep in step.depends_on}}', '"inputs": dict(results)}', ALL),
    ("M61 a step is shown every tool", G, 'tools = tuple(s for s in specs if s["name"] in step.tools)', "tools = specs", ALL),
    ("M62 the step's slice is not enforced", G, "if used >= step.max_calls:", "if False:", ALL),
    ("M63 a step with only refused calls counts as done", G, "if refused and not succeeded:", "if False:", ALL),
    ("M64 a step result keeps its secrets", G, "clean = redaction.redact_secrets(clean, business_text=True, profile=self.profile)", "clean = clean", ALL),
    ("M65 an instruction-like step result is passed on", G, "        if found.instruction_like or found.incomplete:\n            self._event(events.SUSPICIOUS_INPUT", "        if False:\n            self._event(events.SUSPICIOUS_INPUT", ALL),
    ("M66 a step result is not capped", G, "return clean[: self.limits.max_step_result_chars]", "return clean", ALL),
    ("M67 the result of a fixed call is not capped", G, "result[: self.limits.max_step_result_chars], stop", "result, stop", ALL),
    ("M68 planning is retried once too often", G, "range(1, self.limits.max_plan_retries + 2)", "range(1, self.limits.max_plan_retries + 3)", ALL),
    ("M69 a tool call while planning is ignored", G, '                    raise PlanError("tool_call_in_plan")\n', "                    pass\n", ALL),
    ("M70 the final call may ask for tools", G, 'return ended(self._finish(st, Stop.ERROR, "unexpected_tool_call", cid, pid))', "pass", ALL),
    ("M71 an unfinished plan is reported as complete", G, 'answer = dataclasses.replace(answer, detail="incomplete")', "pass", ALL),
    ("M72 ok ignores the steps", "types.py", 'and all(status == "ok" for _step, status in self.outcomes)', "", ALL),
    ("M73 the approver is asked about a call the budget forbids", G, "if st.calls >= self.limits.max_tool_calls:", "if False:", ALL),
    ("M74 the step number is not traced", L, "round(max(0.0, self.clock() - began), 3), step))", "round(max(0.0, self.clock() - began), 3)))", ALL),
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
