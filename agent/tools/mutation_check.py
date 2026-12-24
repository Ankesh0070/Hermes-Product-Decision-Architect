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
U = "unambiguous.py"
E = "execution.py"
V = "verify.py"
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
    ("M27 the run's correlation id is not passed to the tool runner", L, "correlation_id=cid)\n        except ToolDenied as err:", "correlation_id=\"\")\n        except ToolDenied as err:", ALL),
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
    ("M56 the approval is not asked for", G, "        if not refuse and self.policy.needs_approval(tool.permission):\n", "        if False:\n", ALL),
    ("M57 the approver can alter the arguments", G, "MappingProxyType(step.arguments()), step.call_arguments,", "step.arguments(), step.call_arguments,", ALL),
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
    ("M75 an approval may show a string that hides something", P,
     '_check(is_unambiguous(value), "ambiguous_text", final=True)', "pass", ALL),
    ("M76 odd characters and spaces pass", U, 'return category[0] in "CZ" or code in _BLANK or _within(code, _IGNORABLE)', "return False", ALL),
    ("M77 blank glyphs pass", U, "code in _BLANK or ", "", ALL),
    ("M78 default-ignorable characters pass", U, " or _within(code, _IGNORABLE)\n", "\n", ALL),
    ("M79 a joiner passes anywhere", U, "return not _joiner_shows(text, index)", "return False", ALL),
    ("M80 a selector passes anywhere", U, "return not _selector_shows(text, index)", "return False", ALL),
    ("M81 text that is not NFC passes", U, ' or unicodedata.normalize("NFC", text) != text', "", ALL),
    ("M82 spaces at the ends pass", U, "text != text.strip() or ", "", ALL),
    ("M83 stray and stacked marks pass", U, "_marks_problem(text) or ", "", ALL),
    ("M84 look-alike letters inside a word pass", U, " or _mixed_word(text)", "", ALL),
    ("M85 a ZWNJ after a letter that never joins passes", U, " and not _within(ord(left), _RIGHT_JOINING)", "", ALL),
    ("M86 the approver is not given the exact payload", G, "MappingProxyType(step.arguments()), step.call_arguments,",
     'MappingProxyType(step.arguments()), "",', ALL),
    ("M87 arguments are not validated with the plan", P, '_check(arguments_fit(tools[name], arguments), "bad_call")', "pass", ALL),
    ("M88 arguments are not validated again before the question", G,
     'refuse = "" if arguments_fit(tool, step.arguments()) else "bad_arguments"', 'refuse = ""', ALL),
    ("M89 a call refused early still reaches the runner", L, "            if refuse:\n", '            if refuse == "not_in_step":\n', ALL),
    ("M90 a fixed call with a withheld result is a success", G, '"withheld": "withheld", ', "", ALL),
    ("M91 a step that saw a withheld result is a success", G, 'withheld += outcome == "withheld"', "pass", ALL),
    ("M92 a withheld step text is a success", G, "if withheld or result is None:", "if withheld:", ALL),
    ("M93 a refusal that was never made good is forgotten", G, "if unmet:", "if False:", ALL),
    ("M94 words that clean away to nothing are a result", G, " if clean.strip() else None", "", ALL),
    ("M95 results copied into a step are not counted", G,
     'self._charge(st, {key: data[key] for key in ("goal", "step", "inputs")})', "pass", ALL),
    ("M96 results copied into the final call are not counted", G, 'self._charge(st, {"goal": plan.goal, "steps": report})', "pass", ALL),
    ("M98 a ZWNJ after a virama passes with nothing to show it", U,
     'return text[index] == _ZWJ or (unicodedata.category(after or " ")[0] == "L" and not after.isascii())', "return True", ALL),
    ("M99 a digit splits a look-alike word", U, 'elif kind not in "MN" and', 'elif kind not in "M" and', ALL),
    ("M97 copies are counted shorter than they are sent", G, "st.chars += len(envelope.render(copied))", "st.chars += len(str(copied)) // 2", ALL),
    ("M100 other than ASCII is allowed by default", A, 'approval_text: str = "ascii" ', 'approval_text: str = "multilingual" ', ALL),
    ("M101 any policy word is accepted", A, "if self.approval_text not in APPROVAL_TEXT:", "if False:", ALL),
    ("M102 non-ASCII arguments pass without the opt-in", P,
     '_check(approval_text == "multilingual" or value.isascii(), "non_ascii_text", final=True)', "pass", ALL),
    ("M103 non-ASCII headings pass without the opt-in", P, ' and (approval_text == "multilingual" or text.isascii())', "", ALL),
    ("M104 a heading may hide something", P, "_check(is_unambiguous(text) and _one_line(text)", "_check(_one_line(text)", ALL),
    ("M105 a heading may hold a line break", P, '"\\n" not in text and ', "", ALL),
    ("M106 a heading may hold a double space", P, ' and "  " not in text', "", ALL),
    ("M107 an invisible character in an argument is not flagged", P,
     '_check(screening.strip_invisible(value) == value, "text_flagged", final=True)', "pass", ALL),
    ("M108 a refused value is put back to the model", G, "if err.final:", "if False:", ALL),
    ("M109 the spelling of a path is not checked with the plan", P,
     '_check(bound_paths(tools[s.call_name], arguments) is not None, "ambiguous_path", final=True)', "pass", ALL),
    ("M110 a path may resolve to another spelling", P, 'return str(target) if str(target) == str(base.joinpath(*parts)) else ""',
     "return str(target)", ALL),
    ("M111 device names pass", P, 'p.split(".")[0].rstrip().lower() in _DEVICES', "False", ALL),
    ("M112 empty and dot parts pass", P, 'p in ("", ".", "..") or ', "", ALL),
    ("M113 backslashes and colons pass", P, '"\\\\" in value or ":" in value or ', "", ALL),
    ("M114 nothing is checked again after the answer", G, "stale = answer and (", "stale = False and (", ALL),
    ("M115 a replaced tool is not noticed", G, "self.runner.registry.get(step.call_name) is not tool", "False", ALL),
    ("M116 a changed document is not noticed", G, "or self._asked_about(principal, plan, step, tool, run_id) != payload)",
     ")", ALL),
    ("M117 the binding leaves out the run", A, '"v": 1, "run": run, ', '"v": 1, ', ALL),
    ("M118 the binding leaves out the caller", A, '"principal": principal, ', "", ALL),
    ("M119 the binding leaves out the goal", A, '"goal": goal, ', "", ALL),
    ("M120 the binding leaves out the title", A, '"title": title, ', "", ALL),
    ("M121 the binding leaves out the resolved paths", A, '"paths": dict(paths)}', '"paths": {}}', ALL),
    ("M122 every run has the same id", G, "run_id = secrets.token_hex(16)", 'run_id = "0" * 32', ALL),
    ("M123 the binding is not the digest of the document", G, "payload, binding_of(payload))", 'payload, "0" * 64)', ALL),
    ("M124 a link that appears later is not refused before asking", G, "if bound_paths(tool, step.arguments()) is None:",
     "if False:", ALL),
    ("M125 a person is asked with nothing to bind to", G, "if payload and self.approver is not None:",
     "if self.approver is not None:", ALL),
    ("M126 look-alike forms of ASCII pass", U, "if any(_ascii_imitation(ch) for ch in text):", "if False:", ALL),
    ("M127 the listed imitations pass", U, "if ch in _IMITATORS:", "if False:", ALL),
    ("M128 ordinal signs are refused like imitations", U, " or ch in _ORDINALS", "", ALL),
    ("M129 two digit systems in a number pass", U, " or _mixed_digits(text)", "", ALL),
    ("M130 mixed direction passes", U, " or _mixed_direction(text)", "", ALL),
    # ------------------------------------------------------------------------------------------------ outcomes and recovery
    ("M131 a call that may have happened is called refused", E, "    return CallState.UNKNOWN\n", "    return CallState.REFUSED\n", ALL),
    ("M132 every tool is taken to be read-only", L, "return tool is not None and tool.name in self.execution.read_only_tools",
     "return tool is not None", ALL),
    ("M133 a call that may have happened is made again", L, "if not refuse and sig in st.unknown:", "if False:", ALL),
    ("M134 the approver is asked about a call that will not be made", G, "if not refuse and sig in st.unknown:", "if False:", ALL),
    ("M135 a gated tool is taken to be read-only", G, "return super()._read_only(tool) and not self.policy.needs_approval(tool.permission)",
     "return super()._read_only(tool)", ALL),
    ("M136 a gated tool may be listed as read-only", G, "        if gated:\n", "        if False:\n", ALL),
    ("M137 a refusal is retried", L, "if not (state == CallState.FAILED and", "if not (state != CallState.DONE and", ALL),
    ("M138 the retry limit is ignored", L, "return (attempt <= self.execution.tool_retries", "return (attempt <= 3", ALL),
    ("M139 a retry goes past the tool-call limit", L, "and st.calls < self.limits.max_tool_calls", "and True", ALL),
    ("M140 a retry goes past the step's slice", L, "and (room is None or attempt <= room)", "and True", ALL),
    ("M141 a replaced tool is retried", L, "and self.runner.registry.get(name) is tool", "and True", ALL),
    ("M142 a retry ignores cancel and the budgets", L, "and self._over(st, cancel) is None)", "and True)", ALL),
    ("M143 no record is kept", L, "        st.records.append(CallRecord(st.calls, step, known, attempt, state, withheld))\n",
     "        pass\n", ALL),
    ("M144 an unknown call does not mark its step", G, "                    unknown = True\n", "                    pass\n", ALL),
    ("M145 a failed call does not mark its step", G, "                    broken.add(name)\n", "                    pass\n", ALL),
    ("M146 a step with a failed call is a success", G, "if unknown or broken:", "if False:", ALL),
    ("M147 a failed literal call is a success", G, '"failed": "call_failed", "unknown": "call_failed", ', "", ALL),
    ("M148 model retries are not bounded by the policy", L, "if retried >= self.execution.model_retries:", "if retried >= 3:", ALL),
    ("M149 a model retry ignores the budgets", L, "                over = self._before_model(st, cancel)\n",
     "                over = None\n", ALL),
    ("M150 failures are reported as refusals", L, '(Stop.ERROR, "too_many_failures")', '(Stop.DENIED, "tool_denied")', ALL),
    ("M151 retries do not come out of the step's slice", G, "used += st.calls - before - 1", "used += 0", ALL),
    ("M152 a broken runner is recorded as harmless", L, "CallState.FAILED if read_only else CallState.UNKNOWN", "CallState.REFUSED", ALL),
    ("M153 a crash is told to the model as a refusal", L, '"error": FAILED_TEXT if state == CallState.FAILED else UNKNOWN_TEXT}',
     '"error": DENIED_TEXT}', ALL),
    ("M154 a handler that ran is taken not to have", L, 'handler_ran=getattr(err, "handler_ran", True)', "handler_ran=False", ALL),
    ("M155 an unbounded retry count is accepted", E, "or not 0 <= value <= MAX_RETRIES:", "or value < 0:", ALL),
    ("M156 a provider state of any type is accepted", L, "if not isinstance(turn.provider_state, str):", "if False:", ALL),
    ("M157 the provider state is not counted", L, " + len(state)\n", "\n", ALL),
    ("M158 the provider state is dropped", L, "calls), provider_state=state)", "calls))", ALL),
    ("M159 a planned step drops its provider state", G, "transcript.append(self._assistant(text, calls, state))",
     "transcript.append(self._assistant(text, calls))", ALL),
    ("M160 a plain run drops its provider state", L, "transcript.append(self._assistant(text, calls, state))",
     "transcript.append(self._assistant(text, calls))", ALL),
    # ------------------------------------------------------------------------------------------------ self-verification (V1)
    ("M161 an unknown effect is not noticed by the checks", V, "unknown.setdefault(signature, record.n)", "pass", ALL),
    ("M162 asking again hides an unknown effect", V, "if signature in unknown:", "if record.state == CallState.UNKNOWN:", ALL),
    ("M163 a refused or failed call passes", V, "elif record.state != CallState.DONE:", "elif False:", ALL),
    ("M164 a withheld result passes", V, "elif record.withheld:", "elif False:", ALL),
    ("M165 a call is made good by any call of the tool", V, "last[signature] = record", "last[record.tool] = record", ALL),
    ("M166 a tool step needs no call", V, 'elif step.kind == "tool" and not any(', "elif False and not any(", ALL),
    ("M167 a step that was not ok passes", V, 'elif status != "ok":', "elif False:", ALL),
    ("M168 a step with an unknown call is judged by its status", V, "if any(r.state == CallState.UNKNOWN for r in mine):", "if False:", ALL),
    ("M169 a step never reached passes", V, 'status_of.get(step.id, "stopped")', 'status_of.get(step.id, "ok")', ALL),
    ("M170 a run that did not finish passes", V, "finished = stop == Stop.DONE", "finished = True", ALL),
    ("M171 verified without claim checks", V, "else VerificationStatus.UNVERIFIED\n", "else VerificationStatus.VERIFIED\n", ALL),
    ("M172 nothing to do is called clean", V, "elif records or any(", "elif True or any(", ALL),
    ("M173 reads are listed as effects", V, "and effectful(r.tool))", ")", ALL),
    ("M174 any verification mode is accepted", V, 'if self.mode != "report":', "if False:", ALL),
    ("M175 anything is accepted as a policy", L, "if verification is not None and not isinstance(verification, VerificationPolicy):", "if False:", ALL),
    ("M176 the checks run without being asked for", L, "        if self.verification is None:\n", "        if False:\n", ALL),
    ("M177 what a record asked for is not kept apart", L, "st.signatures.append(sig)", 'st.signatures.append("")', ALL),
    ("M178 a broken check breaks the run", L, "            report = not_checked()\n", "            raise\n", ALL),
    ("M179 a failed verification is not recorded", L, "if report.actions in (ActionsState.FAILED, ActionsState.UNRESOLVED):", "if False:", ALL),
    ("M180 the plan's steps are not checked", G, "return self._verified(st, result, cid, pid, plan.order)", "return self._verified(st, result, cid, pid)", ALL),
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
