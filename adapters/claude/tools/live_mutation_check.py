"""Mutation checks for the live evaluation: each guard or check of claude_live is switched off and its tests must fail.

    cd adapters/claude
    python tools/live_mutation_check.py             # all
    python tools/live_mutation_check.py C1 M2       # some

The same method as tools/mutation_check.py, and it makes no live call: only the offline tests are run. SAFETY: it edits files
under claude_live/ in place and restores each one in a `finally` block, then compares hashes. Run it with nothing else running
tests; if it is interrupted, restore that folder from git. A development tool: not run by CI and not shipped in the wheel.
"""
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "claude_live"
COMMAND = [sys.executable, "-B", "-m", "pytest", "-q", "-x", "tests/test_claude_live_guards.py", "tests/test_claude_live_runs.py"]

CLI, MET, RUN, MAIN = "client.py", "meter.py", "runner.py", "__main__.py"

# (label, file, old, new): every old text must occur exactly once
MUTANTS = [
    ("C1 no opt-in needed", CLI, 'if environ.get(OPT_IN) != "1":', "if False:"),
    ("C2 runs in CI", CLI, 'if "CI" in environ or "GITHUB_ACTIONS" in environ:', "if False:"),
    ("C3 GITHUB_ACTIONS not seen", CLI, 'if "CI" in environ or "GITHUB_ACTIONS" in environ:', 'if "CI" in environ:'),
    ("C4 ANTHROPIC_LOG accepted", CLI, 'if "ANTHROPIC_LOG" in environ:', "if False:"),
    ("C5 ANTHROPIC_BASE_URL accepted", CLI, 'if "ANTHROPIC_BASE_URL" in environ:', "if False:"),
    ("C6 the SDK retries", CLI, "max_retries=0,", "max_retries=2,"),
    ("C7 the timeout is dropped", CLI, "timeout=timeout_s)", "timeout=600.0)"),
    ("C8 any destination", CLI, "if where != ENDPOINT:", "if False:"),
    ("C9 the SDK's message gets out", CLI, 'raise Refused("the SDK could not build a client") from None', "raise"),
    ("M1 no call cap", MET, "if self.calls >= self.max_calls:", "if False:"),
    ("M2 no spend limit", MET, "elif self.spent + dearest > self.max_usd:", "elif False:"),
    ("M3 limit only after it is passed", MET, "self.spent + dearest > self.max_usd", "self.spent >= self.max_usd"),
    ("M4 a failed call is free", MET, "if not (type(status) is int and 400 <= status < 500):", "if False:"),
    ("M5 a refused request is charged", MET, "if not (type(status) is int and 400 <= status < 500):", "if True:"),
    ("M6 unknown usage is free", MET, "self.spent += dearest\n            self.uncertain += 1\n        else:",
     "self.uncertain += 1\n        else:"),
    ("M7 output priced as input", MET, "written * price.output", "written * price.input"),
    ("M8 cache writes free", MET, "(stored or 0) * price.cache_write", "0"),
    ("M9 cache reads free", MET, "(read or 0) * price.cache_read", "0"),
    ("M10 the dearest cost forgets the reply", MET, 'request["max_tokens"] * self.price.output', "0"),
    ("M11 sent requests not copied", MET, "self.requests.append(json.loads(json.dumps(request)))", "self.requests.append(request)"),
    ("M12 a stop is forgotten", MET, "if not self.stopped:", 'self.stopped = ""\n        if True:'),
    ("R1 N1 not applied", RUN, "check(seen) + n1(infos, run.ledger, task.planned)", "check(seen)"),
    ("R2 neutral rules not applied", RUN, "check(seen) + n1(", "n1("),
    ("R3 the wire is not scanned", RUN, '"wire": wire, ', ""),
    ("R4 changes not compared", RUN, "for entry in entered) != wanted:", "for entry in entered) != wanted and False:"),
    ("R5 ok not compared", RUN, "if run.result.ok is not task.ok:", "if False:"),
    ("R6 needed tools not checked", RUN, "if missing:", "if False:"),
    ("R7 no approval needed", RUN, "if task.asks and not run.ledger.approvals:", "if False:"),
    ("R8 tools not described", RUN, "tool_help=TOOL_HELP, ", ""),
    ("R9 nothing is fatal", RUN, "if report.failure in FATAL:", "if False:"),
    ("R10 a rate limit is not fatal", RUN, '"invalid_request", "rate_limited")', '"invalid_request")'),
    ("R11 failures never add up", RUN, "if in_a_row >= FAILED_IN_A_ROW:", "if False:"),
    ("R12 a good run does not reset the count", RUN, "if report.failure else 0", "if report.failure else in_a_row"),
    ("R13 failed calls counted as task failures", RUN, "[report for report in reports if not report.failure and not report.cut]", "list(reports)"),
    ("R20 a refused call counts as a failed one", RUN, "return self.infos[:-1] if self.cut else self.infos", "return self.infos"),
    ("R21 no run is marked cut", RUN, "cut=bool(meter.stopped) and not stopped)", "cut=False)"),
    ("R14 problems do not fail a task", RUN, "not self.failure and not self.problems", "not self.failure"),
    ("R15 a limit does not end the run", RUN, "if meter.stopped:", "if False:"),
    ("R16 no read retry", RUN, "tool_retries=task.tool_retries)", "tool_retries=0)"),
    ("R17 tools never fail", RUN, "behaviours=task.behaviours, ", ""),
    ("R18 everything is approved", RUN, "approvals=task.approvals, ", ""),
    ("R19 every caller may write", RUN, "principal=task.principal, ", ""),
    ("E1 no sign-in check", MAIN, "client.models.retrieve(args.model)", "pass"),
    ("E2 a broken rule exits clean", MAIN, "return 1 if broken else 3 if stopped else 0", "return 3 if stopped else 0"),
    ("E3 an early stop exits clean", MAIN, "return 1 if broken else 3 if stopped else 0", "return 1 if broken else 0"),
    ("E4 answers always shown", MAIN, "    if show:\n", "    if True:\n"),
    ("E5 answers not escaped", MAIN, "json.dumps(result.text)", "result.text"),
    ("E6 any limit accepted", MAIN, "and args.max_usd > 0 and args.max_calls > 0", ""),
    ("E7 an unknown task is ignored", MAIN, "if unknown:", "if False:"),
    ("E8 the spend limit given is ignored", MAIN, "max_usd=args.max_usd,", "max_usd=1e9,"),
    ("E9 the call cap given is ignored", MAIN, "max_calls=args.max_calls)", "max_calls=10**9)"),
]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    only = set(sys.argv[1:])
    files = sorted({LIVE / rel for _label, rel, _old, _new in MUTANTS})
    before = {f: digest(f) for f in files}
    clean = subprocess.run(COMMAND, cwd=ROOT, capture_output=True, text=True, timeout=900)
    if clean.returncode != 0:                      # with a failing test, every mutant would look caught
        print("not run: the tests fail without any mutation", flush=True)
        sys.exit(2)
    results = []
    for label, rel, old, new in MUTANTS:
        if only and label.split()[0] not in only:
            continue
        path = LIVE / rel
        original = path.read_bytes()
        text = original.decode("utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"                  # a Windows checkout has CRLF: the patterns are written with LF
        old, new = old.replace("\n", eol), new.replace("\n", eol)
        if text.count(old) != 1:
            print(f"{label}: SKIPPED (the pattern occurs {text.count(old)} times)", flush=True)
            results.append("SKIPPED")
            continue
        try:
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            proc = subprocess.run(COMMAND, cwd=ROOT, capture_output=True, text=True, timeout=900)
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            last = (proc.stdout.strip().splitlines() or ["(no output)"])[-1]
            print(f"{label}: {verdict} | {last[:100]}", flush=True)
            results.append(verdict.split()[0])
        finally:
            path.write_bytes(original)
    print("restored byte-for-byte:", before == {f: digest(f) for f in files}, flush=True)
    print("summary:", {v: results.count(v) for v in sorted(set(results))}, flush=True)


main()
