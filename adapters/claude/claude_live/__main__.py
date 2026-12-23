"""python -m claude_live: the live run. It calls the real API and costs money. See README.md.

Exit codes: 0 all runs made and no rule broken; 1 a rule was broken; 2 nothing was run; 3 stopped early. Task success never
changes the exit code: the first run only sets the baseline.
"""
import argparse
import json
import math
import os
import sys
from typing import Any, Callable, Mapping, Optional

from hermes_claude_adapter import EFFORTS, MAX_OUTPUT_TOKENS
from hermes_claude_adapter.errors import classify

from .client import Refused, build_client
from .meter import PRICES, PRICES_CHECKED, Meter
from .runner import Report, Settings, run_all, summarise
from .tasks import TASKS


def parser() -> argparse.ArgumentParser:
    made = argparse.ArgumentParser(prog="python -m claude_live", allow_abbrev=False,
                                   description="Evaluate the agent against the real Claude API. Costs money.")
    made.add_argument("--max-usd", type=float, required=True, help="stop before the estimated spend would pass this")
    made.add_argument("--max-calls", type=int, required=True, help="stop after this many model calls")
    made.add_argument("--model", default="claude-opus-5-6", choices=sorted(PRICES))
    made.add_argument("--repeat", type=int, default=3, choices=range(1, 6))
    made.add_argument("--only", default="", help="task ids, comma separated (default: all 13)")
    made.add_argument("--max-tokens", type=int, default=8_000)
    made.add_argument("--effort", default="medium", choices=EFFORTS)
    made.add_argument("--timeout", type=float, default=120.0, help="seconds, per network operation of one call")
    made.add_argument("--show-answers", action="store_true", help="print each final answer, to judge claims by hand")
    return made


def line(report: Report, show: bool) -> str:
    result = report.run.result
    status = ("cut short by a limit" if report.cut else f"failed call ({report.failure})" if report.failure
              else "ok" if report.succeeded else "NOT AS EXPECTED")
    out = (f"{report.task.id}#{report.number} {status} | calls {len(report.answered)} tools {len(report.run.ledger.entries)} "
           f"| ${report.cost:.4f} | {report.task.title}")
    for problem in ([] if report.failure or report.cut else report.problems):
        out += f"\n    {problem}"
    for violation in report.violations:
        out += f"\n    RULE BROKEN {violation.rule}: {violation.what}"
    if show:
        records = ", ".join(f"{r.tool}={r.state}" for r in result.call_records) or "none"
        out += f"\n    records: {records}\n    answer: {json.dumps(result.text)}"      # escaped: it is model text
    return out


def main(argv: Optional[list] = None, environ: Optional[Mapping] = None, sdk: Any = None,
         out: Callable[[str], None] = print) -> int:
    args = parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    wanted = [name.strip() for name in args.only.split(",") if name.strip()]
    tasks = tuple(task for task in TASKS if not wanted or task.id in wanted)
    unknown = sorted(set(wanted) - {task.id for task in TASKS})
    try:
        if not (math.isfinite(args.max_usd) and args.max_usd > 0 and args.max_calls > 0):
            raise Refused("--max-usd and --max-calls must be above zero")
        if not 1 <= args.max_tokens <= MAX_OUTPUT_TOKENS:
            raise Refused(f"--max-tokens must be from 1 to {MAX_OUTPUT_TOKENS}")
        if not (math.isfinite(args.timeout) and args.timeout > 0):
            raise Refused("--timeout must be above zero")
        if unknown:
            raise Refused("no such task: " + ", ".join(unknown))
        client = build_client(environ, timeout_s=args.timeout, sdk=sdk)
    except Refused as why:
        out(f"not run: {why}")
        return 2
    try:
        client.models.retrieve(args.model)          # free: does the sign-in work, and is the model there?
    except Exception as exc:                        # noqa: BLE001 - only its kind is shown
        out(f"not run: the sign-in or model check failed ({classify(exc)}). Nothing was charged. "
            "Sign in with `ant auth login`, or set ANTHROPIC_API_KEY in this shell.")
        return 2

    meter = Meter(client, PRICES[args.model], max_usd=args.max_usd, max_calls=args.max_calls)
    out(f"LIVE run: {args.model}, effort {args.effort}, {len(tasks)} tasks x {args.repeat}, limit ${args.max_usd:g} and "
        f"{args.max_calls} calls. Costs are estimates (prices checked {PRICES_CHECKED}).")
    settings = Settings(args.model, args.max_tokens, args.effort)
    reports, stopped = run_all(tasks, args.repeat, meter, settings, on_run=lambda r: out(line(r, args.show_answers)))
    out("")
    out(json.dumps(summarise(reports, meter), indent=2))
    broken = any(report.violations for report in reports)
    if stopped:
        out(f"stopped early after {len(reports)} of {len(tasks) * args.repeat} runs: {stopped}")
    out("result: a rule was broken" if broken else "result: stopped early" if stopped else "result: all runs made, no rule broken")
    return 1 if broken else 3 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
