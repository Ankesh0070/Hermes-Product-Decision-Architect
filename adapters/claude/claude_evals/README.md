# The offline evaluation, through the adapter

```
cd adapters/claude
python -m claude_evals
```

It runs the scenarios of [`agent/evals`](../../../agent/evals/README.md) again with `ClaudeModel` and the fake client between the
loop and the scripted model, and scenarios that only an adapter can have. No SDK, no key, no network, no cost.

```
loop -> ClaudeModel -> FakeClient -> the scripted model decides the reply -> back as API content blocks
```

**What it shows:** with this adapter in front, the loop comes to the same outcomes; a reply that was refused, cut off or unreadable
runs no tool; a failed call becomes a fixed word; no planted secret is sent or reported.
**What it does not show:** that the real API behaves as the fake client does. No request has ever been sent to it.

## What has to hold

1. Each scenario comes to what it states.
2. **Parity:** a shared scenario equals the neutral harness's own snapshot (`agent/evals/golden.json`): the same stop, records,
   outcomes, tool entries, approvals, requests and trace.
3. The neutral rules I1 to I8 and T1, with the requests sent to the client and the call reports also scanned for the secret.
4. **N1:** a tool is entered only after a reply that stopped with `tool_use` and was read (in a planned run also after `end_turn`,
   when a fixed step of the plan runs).
5. **N2:** the client refused no request. Every reply carries a thinking block, so this includes: each earlier reply went back
   unchanged, after exactly what came before it.
6. The run is the same when repeated, request byte for byte once the random ids are replaced.

`golden.json` here holds what went over the wire: keys, roles, block types, tool names and what was reported. No text. It is
written only by `python -m claude_evals --update-golden`, which refuses while anything fails.

## Scenarios

| ids | |
|---|---|
| G, R, T, L, B, C, K | the neutral scenarios, unchanged |
| S01 to S10 | stop reasons: each reply that must not be acted on asks for a write |
| F01 to F14 | failed calls, one per failure kind, and retries; each error's message holds the planted secret |

Three neutral scenarios are not replayed, because through the adapter they are not the same. A test fails if one of them stops
differing.

| id | why |
|---|---|
| R02 | the adapter only ever returns a `Turn`, so a reply of the wrong shape can not reach the loop |
| R03 | the adapter refuses a number that is not JSON as `bad_response` before the loop sees it (F11) |
| B05 | the character budget counts the adapter's `provider_state` too, so it is reached earlier |

`bad_transcript` has no scenario: the loop does not build a transcript the adapter refuses. The adapter's unit tests cover it.

## Known limits

Those of the neutral harness, and: **F13** — the loop can not tell a failure that can succeed on retry from one that can not, so
with `model_retries` above 0 an `auth` failure is tried again. Token and cost numbers are not reported: offline they are scripted.

## Tests

`tests/test_claude_evals_*.py` run with the adapter's tests. `python tools/evals_mutation_check.py` switches this evaluation's
checks, and some of the adapter's rules, off one at a time and requires it to notice. CI runs both evaluations in the `evals` job,
in a network namespace with no route out.
