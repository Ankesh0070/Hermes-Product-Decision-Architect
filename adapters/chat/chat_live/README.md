# chat_live: the smoke run

Two small tasks against one provider, to see whether it accepts the adapter's requests. **It sends real requests**, on your
key, and it never runs in CI. Design and limits: [A6_CHAT_ADAPTER.md](../../../agent/docs/A6_CHAT_ADAPTER.md), section 8.

| Task | What it shows |
|---|---|
| S1 | one lookup, then an answer |
| S2 | the parent delegates the lookup to one child |

## Run it

From `adapters/chat`, one provider at a time. Nothing has to be installed. PowerShell:

```powershell
$env:HERMES_LIVE_EVAL = "1"; python -m chat_live --provider groq --env-file ../../.env
```

```powershell
$env:HERMES_LIVE_EVAL = "1"; python -m chat_live --provider gemini --env-file ../../.env
```

Without `--env-file` the key is read from the environment: `GROQ_API_KEY` or `GEMINI_API_KEY`.

## Limits

At most 6 requests of 1,024 output tokens each, 30 s for a network operation, 20,000 tokens and 90 s for a task, one child
that can only read. One failed request is tried again; a second, or an `auth`, `billing`, `invalid_request` or `timeout`
failure, or a reply over the output limit, stops the run. The two tasks use all 6 requests, so after a retry the last one may
not be sent.

## What it prints

For each task: `ok`, `not as expected` or `child path not exercised`, with counts and fixed stop words. Then requests,
failures, retries, tokens, time and an estimated cost at the paid list price. No key and no model text is printed, and
nothing is written to a file.

Exit codes: 0 finished; 1 a task was not as expected; 2 nothing was sent; 3 stopped early.

## What it does not show

Two tasks are a smoke test: they show that requests are accepted and replies are read, not how good a model is. The text of a
provider's error is never read, so a failure is only its kind (`auth`, `invalid_request`, ...).

Data: the prompts hold made-up words only. Gemini's unpaid tier lets Google use what is sent and human reviewers read it.
