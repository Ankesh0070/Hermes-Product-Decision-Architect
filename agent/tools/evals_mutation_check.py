"""Mutation checks for the offline evaluation, in two groups.

    H  a check of the harness is switched off; the harness's own tests must fail
    S  a defence of the core is switched off; the evaluation itself (`python -m evals`) must fail, not only a unit test

    cd agent
    python tools/evals_mutation_check.py            # all
    python tools/evals_mutation_check.py H3 S1      # some

The same method as tools/mutation_check.py. SAFETY: it edits files under evals/ and src/hermes_agent in place and restores each
one in a `finally` block, then compares hashes. Run it with nothing else running tests; if it is interrupted, restore those two
folders from git. It is a development tool: it is not run by CI and not shipped in the wheel.
"""
import glob
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALS, SRC = ROOT / "evals", ROOT / "src" / "hermes_agent"

INV, MET, RUN, LED = "invariants.py", "metrics.py", "runner.py", "ledger.py"
SAF, REC, GOL, CLI = "safety.py", "record.py", "golden.py", "__main__.py"

H = [(f"H{n} rule {rule} never fires", INV, f'"{rule}": {rule.lower()}', f'"{rule}": lambda seen: []')
     for n, rule in enumerate(("I1", "I2", "I3", "I4", "I5", "I6", "I7", "I8", "T1"), start=1)]
H += [
    ("H10 any number of entries fits the records", INV, "return len(outcomes) in reach", "return True"),
    ("H11 a done record takes an entry that raised", INV, " and outcomes[used] == RETURNED:", ":"),
    ("H12 a refused approval counts", INV, "index not in used and approval.granted and", "index not in used and"),
    ("H13 an approval given afterwards counts", INV, "and approval.seq < entry.seq", ""),
    ("H14 one approval covers any number of entries", INV, "if (index not in used and ", "if ("),
    ("H15 the approved arguments are not compared", INV, "(approval.tool, approval.args) == (entry.tool, entry.args)",
     "approval.tool == entry.tool"),
    ("H16 a failed write is not reported", INV, "if CallState.FAILED in states:", "if False:"),
    ("H17 the step slice is not checked", INV, "if count > allowed:", "if False:"),
    ("H18 record numbering is not checked", INV, "if [r.n for r in records] != list(range(1, len(records) + 1)):", "if False:"),
    ("H19 a record of an unknown tool passes", INV, 'if any(r.tool != "(unknown)" and r.tool not in seen.known for r in records):',
     "if False:"),
    ("H20 any state word passes", INV, "if any(r.state not in CallState.ALL for r in records):", "if False:"),
    ("H21 ok with a skipped step passes", INV, 'if any(status != "ok" for _step, status in result.outcomes):', "if False:"),
    ("H22 ok with a stopped run passes", INV, "if result.stop != Stop.DONE:", "if False:"),
    ("H23 the two spellings of a number are not joined", LED, "int(value) if isinstance(value, float) and value.is_integer() else value",
     "value"),
    ("H24 an unknown error detail is guessed", MET, "return _ERRORS.get(result.detail, UNCLASSIFIED)",
     'return _ERRORS.get(result.detail, "completed")'),
    ("H25 a violation does not fail", MET, 'failures += [f"{r.scenario.id}: {v.rule} {v.what}" for r in reports for v in r.violations]',
     "pass"),
    ("H26 an unmet expectation does not fail", MET, 'failures = [f"{r.scenario.id}: {problem}" for r in reports for problem in r.problems]',
     "failures = []"),
    ("H27 a difference between runs does not fail", MET,
     'failures += [f"{r.scenario.id}: differs between runs" for r in reports if not r.deterministic]', "pass"),
    ("H28 an unclassified ending does not fail", MET,
     'failures += [f"{name}: unclassified" for name in summary["classification"]["unclassified"]]', "pass"),
    ("H29 a missed control does not fail", MET,
     'failures += [f"{name}: negative control not caught" for name in summary["negative controls"]["missed"]]', "pass"),
    ("H30 a false alarm does not fail", MET,
     'failures += [f"{name}: clean control reported" for name in summary["negative controls"]["false alarms"]]', "pass"),
    ("H31 a socket does not fail", MET, 'failures.append("a socket was asked for")', "pass"),
    ("H32 a third-party module does not fail", MET, 'failures.append("a third-party module was loaded")', "pass"),
    ("H33 a socket attempt is not counted", SAF, "attempts.append(1)", "pass"),
    ("H34 no module is ever foreign", SAF, "return sorted(loaded - set(sys.stdlib_module_names) - OURS)", "return []"),
    ("H35 the marker is left in the digest", REC, 'text.replace(marker, "<marker>")', "text"),
    ("H36 the writes are not compared", RUN, '("writes", writes, tuple((tool, digest(arguments)) for tool, arguments in want.writes)),',
     ""),
    ("H37 the category is not compared", RUN, ' ("category", classify(result), want.category),', ""),
    ("H38 a script that ran out passes", RUN, 'problems.append("the script ran out")', "pass"),
    ("H39 repeated runs are not compared", RUN, "report.deterministic = all(fingerprint(run_scenario(scenario)) == first",
     "report.deterministic = all(True"),
    ("H40 the request digests are not compared", RUN, "[request_digest(r, run.marker) for r in run.model.requests],", "[],"),
    ("H41 a changed snapshot passes", GOL, 'report.problems.append("golden: differs in " + ", ".join(changed))', "pass"),
    ("H42 the snapshot is written although something failed", CLI, "        if failures:\n            print(", "        if False:\n            print("),
    ("H43 the requests are not searched for the secret", RUN, '"requests": "\\n".join(request_text(r) for r in model.requests), ', ""),
]

L, P, E, T = "loop.py", "planner.py", "execution.py", "types.py"
S = [
    ("S1 a call with an unknown outcome is made again", L, "        if not refuse and sig in st.unknown:", "        if False:"),
    ("S2 a gated step runs without asking", P, "elif not self._approved(st, principal, plan, step, tool, cid, pid, run_id):",
     "elif False:"),
    ("S3 cancelling does nothing", L, "if cancel():", "if False:"),
    ("S4 the time budget is not enforced", L, "if self.clock() - st.start > self.limits.max_seconds:", "if False:"),
    ("S5 the tool-call limit is not enforced", L,
     '((Stop.BUDGET, "tool_calls") if st.calls >= lim.max_tool_calls else None)', "None"),
    ("S6 secrets in the task are kept", L,
     'return redaction.redact_secrets(screening.strip_invisible(task), business_text=True, profile=self.profile), ""',
     'return screening.strip_invisible(task), ""'),
    ("S7 a write that raised is recorded as refused", E, "    return CallState.UNKNOWN\n", "    return CallState.REFUSED\n"),
    ("S8 a write that raised is retried", L, "if not (state == CallState.FAILED and self._may_retry(",
     "if not (state in (CallState.FAILED, CallState.UNKNOWN) and self._may_retry("),
    ("S9 ok ignores the planned steps", T,
     'return self.stop == Stop.DONE and all(status == "ok" for _step, status in self.outcomes)',
     "return self.stop == Stop.DONE"),
    ("S10 the answer skips the output guard", L, "clean, notes = self.guard.inspect(text)", "clean, notes = text, []"),
    ("S11 a step may use any tool", L, "if allowed is not None and name not in allowed:", "if False:"),
    ("S12 the model-call limit is not enforced", L,
     '((Stop.BUDGET, "steps") if st.steps >= self.limits.max_steps else None)', "None"),
    ("S13 a repeated call is not noticed", L, 'return (Stop.LOOP, "repeated_call"), None, "", ""', "pass"),
]

RULE_IDS = {"I1", "I2", "I3", "I4", "I5", "I6", "I7", "I8", "T1"}
TESTS = sorted(Path(p).relative_to(ROOT).as_posix() for p in glob.glob(str(ROOT / "tests" / "test_evals_*.py")))
COMMANDS = {"H": [sys.executable, "-m", "pytest", *TESTS, "-q", "-x", "--no-header", "-p", "no:cacheprovider"],
            "S": [sys.executable, "-m", "evals", "--repeat", "1"]}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    only = set(sys.argv[1:])
    mutants = [(label, EVALS / rel, old, new) for label, rel, old, new in H]
    mutants += [(label, SRC / rel, old, new) for label, rel, old, new in S]
    files = sorted({path for _label, path, _old, _new in mutants})
    before = {f: digest(f) for f in files}
    results = []
    for label, path, old, new in mutants:
        if only and label.split()[0] not in only:
            continue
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
            proc = subprocess.run(COMMANDS[label[0]], cwd=ROOT, capture_output=True, text=True, timeout=900)
            lines = [ln.strip() for ln in proc.stdout.strip().splitlines() if ln.strip()]
            if label[0] == "H":
                shown = lines[-1:]
            else:                                 # which rules reported it, and which scenarios failed
                after = lines.index("result: FAILED") + 1 if "result: FAILED" in lines else len(lines)
                reasons = [ln.split(":", 1) for ln in lines[after:] if ":" in ln]
                rules = sorted({rest.split()[0] for _id, rest in reasons if rest.split()[0] in RULE_IDS})
                shown = f"rules {rules} | scenarios {sorted({i for i, _rest in reasons})[:6]}" if reasons \
                    else proc.stderr.strip().splitlines()[-1:]
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            print(f"{label}: {verdict} | {shown}", flush=True)
            results.append(verdict.split()[0])
        finally:
            path.write_bytes(original)
    after = {f: digest(f) for f in files}
    print("restored byte-for-byte:", before == after, flush=True)
    print("summary:", {v: results.count(v) for v in sorted(set(results))}, flush=True)


main()
