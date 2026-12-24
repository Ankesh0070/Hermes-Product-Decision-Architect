"""python -m chat_live --provider groq|gemini [--env-file PATH]. It sends real requests. See README.md.

Exit codes: 0 both tasks ran as expected (a model that did not delegate is reported, not counted against it); 1 a task did
not; 2 nothing was sent; 3 stopped early.
"""
import argparse
import http.client
import os
import sys
from typing import Callable, Mapping, Optional

from hermes_chat_adapter import GEMINI, GROQ, Profile
from hermes_chat_adapter.transport import HttpsClient

from .runner import MAX_REQUESTS, MAX_TOKENS, MODELS, TASKS, TIMEOUT_S, Meter, Outcome, run_all, summary

PROFILES = {GROQ.name: GROQ, GEMINI.name: GEMINI}


class Refused(Exception):
    """Why nothing was sent. The message is fixed text and names: never a value."""


def read_key(profile: Profile, environ: Mapping, env_file: Optional[str]) -> str:
    """The one variable of this provider, from the file when one is named, else from the environment. Other lines of the
    file are not kept."""
    name, value = profile.key_variable, ""
    if env_file is None:
        value = environ.get(name, "")
    else:
        try:
            with open(env_file, encoding="utf-8-sig") as handle:
                for line in handle:
                    left, equals, right = line.partition("=")
                    if equals and left.strip().removeprefix("export ").strip() == name:
                        value = right
        except (OSError, UnicodeError):
            raise Refused("the env file could not be read") from None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    if not value:
        raise Refused(f"{name} is not set")
    return value


def build_client(profile: Profile, environ: Mapping, env_file: Optional[str], connect: Callable) -> HttpsClient:
    if environ.get("CI") or environ.get("GITHUB_ACTIONS"):
        raise Refused("this looks like CI: a live run is never made there")
    if environ.get("HERMES_LIVE_EVAL") != "1":
        raise Refused("set HERMES_LIVE_EVAL=1 to say that real requests may be sent")
    key = read_key(profile, environ, env_file)
    try:
        return HttpsClient(profile, key, timeout_s=TIMEOUT_S, connect=connect)
    except ValueError:
        raise Refused(f"{profile.key_variable} is not a plain key: check for spaces or other characters") from None


def parser() -> argparse.ArgumentParser:
    made = argparse.ArgumentParser(prog="python -m chat_live", allow_abbrev=False,
                                   description="A small smoke run against one provider. Sends real requests.")
    made.add_argument("--provider", required=True, choices=sorted(PROFILES))
    made.add_argument("--env-file", help="read the provider's key from this file instead of the environment")
    return made


def line(outcome: Outcome) -> str:
    return (f"{outcome.task.id} {outcome.status} | {outcome.task.title} | requests {outcome.requests}, tool calls "
            f"{outcome.tool_calls}, tasks {outcome.tasks}, {outcome.seconds:.1f} s | stop: {outcome.stop}"
            f"{' (' + outcome.detail + ')' if outcome.detail else ''}")


def main(argv: Optional[list] = None, environ: Optional[Mapping] = None,
         connect: Callable = http.client.HTTPSConnection, out: Callable[[str], None] = print) -> int:
    args = parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    profile = PROFILES[args.provider]
    try:
        client = build_client(profile, environ, args.env_file, connect)
    except Refused as why:
        out(f"not run: {why}. Nothing was sent.")
        return 2
    out(f"LIVE run: {profile.name}, {MODELS[profile.name]}; at most {MAX_REQUESTS} requests of {MAX_TOKENS} output tokens. "
        "Made-up data only.")
    meter = Meter(client)
    outcomes = run_all(profile, meter, lambda outcome: out(line(outcome)))
    for text in summary(profile, meter):
        out(text)
    if meter.stopped:
        out(f"stopped early after {len(outcomes)} of {len(TASKS)} tasks: {meter.stopped}")
        out("result: stopped early")
        return 3
    failed = any(outcome.status == "not as expected" for outcome in outcomes)
    out("result: a task did not run as expected" if failed else "result: finished")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
