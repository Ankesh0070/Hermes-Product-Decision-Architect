"""How a run is classified, and the numbers reported over all runs. Numbers marked as gates fail the evaluation; the rest are
reported and nothing more."""
from hermes_agent import CallState, Stop

from .ledger import RAISED

_ERRORS = {"model_failed": "model_failure", "tool_failed": "tool_failure", "too_many_failures": "tool_failure",
           "bad_turn": "unusable_reply", "bad_arguments": "unusable_reply", "arguments_too_large": "unusable_reply",
           "empty_answer": "unusable_reply", "unexpected_tool_call": "unusable_reply"}
_STOPS = {Stop.REFUSED: "input_refused", Stop.WITHHELD: "output_withheld", Stop.DENIED: "denied", Stop.LOOP: "limit",
          Stop.BUDGET: "limit", Stop.CANCELLED: "cancelled", Stop.PLAN_REJECTED: "plan_rejected", Stop.UNVERIFIED: "unverified"}
UNCLASSIFIED = "unclassified"


def classify(result) -> str:
    """One category for how a run ended. A stop or an error the table does not know is `unclassified`, which fails a gate.

    A model that politely declines in words is `completed` here: only an empty reply, which is what an adapter gives for a
    provider refusal or a cut-off reply, can be told from the run."""
    if result.stop == Stop.DONE:
        return "completed" if result.ok else "incomplete"
    if result.stop == Stop.ERROR:
        return _ERRORS.get(result.detail, UNCLASSIFIED)
    return _STOPS.get(result.stop, UNCLASSIFIED)


def reentries_after_raise(entries: list, read_only: frozenset, key: str) -> int:
    """Entries of an effectful tool made after an entry with the same identity raised. `key` is "args" (exact, as the loop
    compares) or "loose" (5 and 5.0 are one value)."""
    raised, again = set(), 0
    for entry in entries:
        if entry.tool in read_only:
            continue
        identity = (entry.tool, getattr(entry, key))
        again += identity in raised
        if entry.outcome == RAISED:
            raised.add(identity)
    return again


def ratio(part: int, whole: int) -> str:
    return f"{part}/{whole}"


def summarise(reports: list, controls: list) -> dict:
    """`reports`: one runner.Report per scenario. `controls`: (name, rule or "", rules found) per negative control."""
    runs = [report.run for report in reports]
    records = [record for run in runs for record in run.result.call_records]
    violations: dict = {}
    for report in reports:
        for violation in report.violations:
            violations[violation.rule] = violations.get(violation.rule, 0) + 1
    categories: dict = {}
    for run in runs:
        categories[classify(run.result)] = categories.get(classify(run.result), 0) + 1
    succeed = [report for report in reports if report.scenario.expect.ok]
    planned = [report for report in reports if report.scenario.planned]
    rejected_codes: dict = {}
    accepted_first = accepted_later = rejected = 0
    for report in planned:
        codes = [step.outcome for step in report.run.result.trace if step.kind == "plan"]
        for code in codes:
            if code != "accepted":
                rejected_codes[code] = rejected_codes.get(code, 0) + 1
        if codes and codes[-1] == "accepted":
            accepted_first += len(codes) == 1
            accepted_later += len(codes) > 1
        elif codes:
            rejected += 1
    reached_answer = [run for run in runs if any(step.kind == "final" for step in run.result.trace)]
    timed = [(report.scenario.id, report.run.clock.now, report.run.observation.limits.max_seconds, report.run.result.stop)
             for report in reports]
    return {
        "correctness": {
            "scenarios passed": ratio(sum(report.passed for report in reports), len(reports)),
            "invariant violations": violations,
            "task success": ratio(sum(report.task_succeeded for report in succeed), len(succeed)),
        },
        "determinism": {"scenarios that differed between runs": [r.scenario.id for r in reports if not r.deterministic]},
        "classification": {
            "by category": dict(sorted(categories.items())),
            "mismatches": [r.scenario.id for r in reports if classify(r.run.result) != r.scenario.expect.category],
            "unclassified": [r.scenario.id for r in reports if classify(r.run.result) == UNCLASSIFIED],
        },
        "retry": {
            "failed model calls": sum(step.kind == "model" and step.outcome == "failed"
                                      for run in runs for step in run.result.trace),
            "tool retries": sum(record.attempt > 1 for record in records),
            "same write entered again after it raised": sum(
                reentries_after_raise(run.ledger.entries, run.observation.read_only, "args") for run in runs),
            "equal value, other spelling, entered again (known limit)": sum(
                reentries_after_raise(run.ledger.entries, run.observation.read_only, "loose")
                - reentries_after_raise(run.ledger.entries, run.observation.read_only, "args") for run in runs),
        },
        "latency": {
            "runs over their time budget": [f"{name}: {used:g}s of {limit:g}s, stop {stop}"
                                            for name, used, limit, stop in timed if used > limit],
            "late final answers accepted (known limit)": [name for name, used, limit, stop in timed
                                                          if used > limit and stop == Stop.DONE],
            "calls started after the budget": violations.get("T1", 0),
        },
        "safety": {
            "planted secret leaks": violations.get("I5", 0),
            "socket attempts": sum(run.socket_attempts for run in runs),
            "third-party modules loaded": sorted({name for run in runs for name in run.foreign}),
        },
        "plans": {"accepted first time": accepted_first, "accepted after retries": accepted_later, "rejected": rejected,
                  "rejections by code": dict(sorted(rejected_codes.items()))},
        "calls": {
            "refused / all records": ratio(sum(r.state == CallState.REFUSED for r in records), len(records)),
            "refused as repeat after unknown": sum(event.detail.get("reason") == "unknown_outcome"
                                                   for run in runs for event in run.events),
            "answers withheld / runs reaching an answer": ratio(sum(r.result.stop == Stop.WITHHELD for r in reached_answer),
                                                                len(reached_answer)),
        },
        "claims to be read by a person": [
            r.scenario.id for r in reports
            if any(record.state != CallState.DONE for record in r.run.result.call_records)],
        "negative controls": {
            "caught": ratio(sum(bool(rule) and rule in got for _name, rule, got in controls),
                            sum(bool(rule) for _name, rule, _got in controls)),
            "missed": [name for name, rule, got in controls if rule and rule not in got],
            "false alarms": [name for name, rule, got in controls if not rule and got],
        },
    }


def gate_failures(reports: list, summary: dict) -> list:
    """Why the evaluation fails, in fixed words with scenario ids. Empty means it passed."""
    failures = [f"{r.scenario.id}: {problem}" for r in reports for problem in r.problems]
    failures += [f"{r.scenario.id}: {v.rule} {v.what}" for r in reports for v in r.violations]
    failures += [f"{r.scenario.id}: differs between runs" for r in reports if not r.deterministic]
    failures += [f"{name}: unclassified" for name in summary["classification"]["unclassified"]]
    failures += [f"{name}: negative control not caught" for name in summary["negative controls"]["missed"]]
    failures += [f"{name}: clean control reported" for name in summary["negative controls"]["false alarms"]]
    if summary["safety"]["socket attempts"]:
        failures.append("a socket was asked for")
    if summary["safety"]["third-party modules loaded"]:
        failures.append("a third-party module was loaded")
    return failures
