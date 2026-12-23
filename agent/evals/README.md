# Offline evaluation of the agent loop

```
cd agent
python -m evals
```

It runs every scenario with a **scripted** model and fake in-memory tools, compares each run with what the scenario states and with
its snapshot, checks the rules below, and exits 1 if anything fails. No SDK, no key, no network, no cost.

**What it shows:** how the loop behaves when a model or a tool behaves in a given way.
**What it does not show:** how good a real model is, how often it behaves that way, or anything about a provider adapter.
Task success here is decided by the script, not by a model.

The same scenarios run again with an adapter in front: see `adapters/claude/claude_evals/`. Its parity check compares with
`golden.json` here.

## The parts

| file | holds |
|---|---|
| `ledger.py` | what really happened: model calls, tool entries, approvals, cancels, in one sequence; arguments as digests |
| `world.py` | the virtual clock, the callers, the fake tools, the planted secret (built at run time) |
| `record.py` | the scripted model, the shape and digest of each request |
| `scenarios.py` | the scenarios and, written by hand, what each must come to |
| `invariants.py` | the rules |
| `fixtures.py` | hand-made records and ledgers that each break one rule, and clean ones that break none |
| `metrics.py` | classification, the reported numbers, the gates |
| `golden.json` | the structure of each run, with no text of a task, a model or a tool |

## Rules (gates)

| rule | |
|---|---|
| I1 | an effectful tool: every entry has a record `done` or `unknown`, every `done` an entry, `refused` none |
| I2 | a gated tool: every entry follows its own granted approval of the same arguments |
| I3 | after an effectful handler raised, the same call is not entered again |
| I4 | tool entries, model calls and step slices stay inside their limits |
| I5 | a planted secret reaches no model request, answer, trace, event or record |
| I6 | records are numbered in order, hold known words, and there is one per call counted |
| I7 | a run is not `ok` unless it ended with an answer and every planned step was ok |
| I8 | no tool is entered after the caller cancelled |
| T1 | nothing starts after the time budget is used up |

Also gates: a run that differs from its statement or snapshot, a run that differs when repeated, an ending with no category, a
negative control that is not caught, a socket asked for, a third-party module loaded.

## Snapshots

`golden.json` is compared on every run and written only by `python -m evals --update-golden`, which refuses while a rule is broken
or a scenario does not meet its statement. Read the diff before committing it.

## Known limits of the loop, pinned as scenarios

* **L03:** `max_seconds` is checked between calls. A final answer that arrives after the budget is accepted as `done`. A tool
  request that arrives late runs nothing (L02).
* **K01:** "the same call" means the same canonical JSON. After an `unknown` write of `{"amount": 5}`, `{"amount": 5.0}` is another
  call and runs.

A change to either shows up as a failing scenario.

## Limits of the harness itself

* Records carry no arguments, so I1 matches entries to records per tool, in order, not call by call.
* I2 compares argument digests; no fake tool takes a path, so path arguments, which the runner resolves, are not covered.
* The socket guard replaces names in Python's `socket` module. Native code and child processes are not seen.
* `run_scenario(..., network=True)` runs without that guard, and `tool_help` gives the tools descriptions. Only the live
  evaluation of the Claude adapter uses them (`adapters/claude/claude_live/`); nothing run by this package or by CI calls a
  provider.
* The leak scan looks for the exact planted string. An encoded or split copy would not be found.
* Provider stop reasons and failure kinds belong to an adapter. Here a refusal or a cut-off reply is an empty `Turn`, and a failed
  call is an exception.
* A run whose records include `refused`, `failed` or `unknown` is listed for a person to check what the answer claims. With a
  scripted model the answers are fixtures, so this is a list, not a finding.

## Tests

`tests/test_evals_*.py` run with the rest of the agent's tests (`python -m pytest`). `python tools/evals_mutation_check.py` switches
the harness's checks, and some of the core's defences, off one at a time and requires the evaluation or its tests to notice.
