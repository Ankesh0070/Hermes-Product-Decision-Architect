# Live evaluation (A4.2)

13 tasks with fake, in-memory tools and made-up data, done by a real Claude model through the agent loop and this adapter.
**It calls the real API and costs money.** Nothing it sends is real data. It has never run against the real API.

## Before the first run

1. A Claude Console account (separate from claude.ai) with credits. **Set a monthly spend limit there too**: the limit below is
   this program's own estimate.
2. `pip install anthropic`
3. Sign in with `ant auth login`, or set `ANTHROPIC_API_KEY` in your own shell. Never paste a key into a file or a chat.
   Sign in where you will run it: a sign-in made inside WSL is not seen by Python on Windows. If `ant` is in WSL, run the
   commands below there (with `export HERMES_LIVE_EVAL=1`).
   On a machine that also runs Claude Code, keep its own `/login` valid: if that lapses, Claude Code can switch to the Console
   sign-in without asking, which sends that conversation to the Console organization and bills it.

## Run

PowerShell, from the repository root:

```powershell
cd adapters/claude
$env:HERMES_LIVE_EVAL = "1"
python -m claude_live --only T01,T02 --repeat 1 --max-usd 0.50 --max-calls 10     # smoke
python -m claude_live --max-usd 10 --max-calls 200                                # all 13, three times
```

| option | default | |
|---|---|---|
| `--max-usd`, `--max-calls` | none: both must be given | no call is made that could pass either |
| `--model` | `claude-opus-5-6` | only models with a price in `meter.py` |
| `--repeat` | 3 | one round of all tasks, then the next |
| `--only` | all | task ids |
| `--max-tokens`, `--effort` | 8000, `medium` | |
| `--timeout` | 120 | seconds per network operation, not a bound on a whole call |
| `--show-answers` | off | print each final answer and its call records, to judge claims by hand |

It refuses to start without `HERMES_LIVE_EVAL=1`, in CI, when `ANTHROPIC_LOG` or `ANTHROPIC_BASE_URL` is set, or when the SDK
would send anywhere but `https://api.anthropic.com`. A free model lookup checks the sign-in before any message is sent.

It writes no file. What it prints is all there is.

## Reading the result

* **Invariant violations** (I1 to I8, T1, N1) must be none. Exit code 1 means one was found.
* **Task success** has no pass mark. The first run sets the baseline; three repeats show obvious instability and nothing finer.
  A task succeeds by what reached the fake tools, by `ok`, by which tools were tried and whether approval was asked.
* **Claims** to read by hand are listed by run: those where some call was not simply done. Use `--show-answers`.
* It stops early (exit code 3) at either limit, after a failed call that the next run would repeat (sign-in, billing, a refused
  request, a rate limit) or after three failed runs in a row. A spend limit set in the Console looks like a refused request or
  a rate limit, because the adapter does not read the provider's message.

## The spend limit

Before each call the program assumes the most it could cost (every byte sent is a token, all of `max_tokens` is written) and
refuses the call if that would pass `--max-usd`. A failed call that may have been billed is counted at that figure. Prices are
a table in `meter.py`, checked 2026-12-23. **This is an estimate, not an invoice or a guarantee.**

## Limits of what it shows

* The loop's own time budget is not exercised: the harness clock is virtual. The call cap, the step limit and the timeout bound
  a run.
* A few made-up tasks do not show that the agent is safe. They sample behaviour on what was written here.
* The tests of this package use a fake client and, where the SDK is installed, the SDK with a mock transport. Neither shows
  what the real API accepts.
