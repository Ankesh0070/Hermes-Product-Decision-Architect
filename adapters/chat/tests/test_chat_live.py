"""The smoke run, offline: a stand-in connection, a made-up key and a made-up environment. No request leaves this machine."""
import http.client
import json

import pytest
from chat_live import runner
from chat_live.__main__ import main
from hermes_chat_adapter import GEMINI, GROQ

from chat_helpers import PROFILES, SECRET, call, reply

ON = {"HERMES_LIVE_EVAL": "1"}
MARKER = "model-words-that-are-not-printed"
USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """A test that forgets its stand-in fails instead of calling a provider."""
    def refuse(self):
        raise AssertionError("a test tried to open a real connection")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", refuse)


class Provider:
    """A stand-in for `HTTPSConnection`: one scripted answer for each request. An answer is a reply, an HTTP status or an
    exception."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, host, **options):
        return _Connection(self, host, options)


class _Connection:
    def __init__(self, provider, host, options):
        self.provider, self.host, self.options = provider, host, options

    def set_debuglevel(self, level):
        pass

    def request(self, method, path, body, headers):
        self.provider.requests.append((self.host, path, json.loads(body), headers, self.options["timeout"]))

    def getresponse(self):
        answer = self.provider.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return _Response(answer)

    def close(self):
        pass


class _Response:
    def __init__(self, answer):
        self.status, self.body = (answer, b"") if isinstance(answer, int) else (200, json.dumps(answer).encode())

    def read(self, limit):
        return self.body[:limit]


def answer(*calls, text=None, usage=USAGE, **options):
    return reply(*calls, text=text, usage=usage, **options)


def look(key, number="1"):
    return call("look", {"key": key}, f"c{number}", signature="sig")


def first_task():
    return [answer(look("alpha")), answer(text=f"amber-42 {MARKER}")]


def second_task():
    return [answer(call("delegate_task", {"task": "Look up the key bravo and return its value."}, "d1", signature="sig")),
            answer(look("bravo", "2")), answer(text="cobalt-7"), answer(text=f"cobalt-7 {MARKER}")]


def run(provider, *answers, environ=None, env_file=None):
    server = Provider(*answers)
    lines: list = []
    environ = {**ON, "GROQ_API_KEY": SECRET, "GEMINI_API_KEY": SECRET} if environ is None else environ
    argv = ["--provider", provider.name] + (["--env-file", str(env_file)] if env_file else [])
    code = main(argv, environ=environ, connect=server, out=lines.append)
    text = "\n".join(lines)
    assert SECRET not in text and MARKER not in text
    return code, text, server


# ------------------------------------------------------------------------------------------------------- whole runs
@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_both_tasks(profile):
    code, text, server = run(profile, *first_task(), *second_task())
    assert code == 0 and "result: finished" in text, text
    assert "S1 ok |" in text and "S2 ok |" in text and "tasks 2" in text
    assert "requests sent: 6 of 6; failed: 0; retries: 0" in text
    assert "tokens: input 600, output 120 (of which reasoning, as reported: 0); requests with no usage reported: 0" in text
    price_in, price_out = runner.PRICES[profile.name]
    assert f"estimated cost: USD {(600 * price_in + 120 * price_out) / 1e6:.6f}" in text
    host, path, body, headers, timeout = server.requests[0]
    assert headers["Authorization"] == "Bearer " + SECRET and timeout == 30.0
    assert profile.endpoint == f"https://{host}{path}"
    assert body["model"] == runner.MODELS[profile.name] and body["max_completion_tokens"] == 1024


def test_only_the_delegating_task_is_offered_the_helper_and_the_child_only_the_lookup():
    _code, _text, server = run(GROQ, *first_task(), *second_task())
    offered = [sorted(tool["function"]["name"] for tool in body["tools"]) for _h, _p, body, _a, _t in server.requests]
    assert offered == [["look"]] * 2 + [["delegate_task", "look"], ["look"], ["look"], ["delegate_task", "look"]]


def test_a_child_that_did_not_look_up_is_not_a_success():
    delegate, _look, child_answer, root_answer = second_task()
    code, text, _server = run(GROQ, *first_task(), delegate, answer(text="done"), answer(look("bravo")), root_answer)
    assert code == 1 and "S2 not as expected |" in text, text


def test_a_model_that_does_not_delegate_is_reported_and_not_run_again():
    code, text, server = run(GROQ, *first_task(), answer(look("bravo")), answer(text="cobalt-7"))
    assert code == 0 and "S2 child path not exercised |" in text and len(server.requests) == 4


@pytest.mark.parametrize("answers", [
    [answer(text="amber-42")],                                            # never looked
    [answer(look("alpha")), answer(text="something else")],               # looked, and did not say what it found
    [answer(look("zulu")), answer(text="amber-42")],                      # looked up another key
])
def test_a_first_task_that_did_not_do_what_it_says(answers):
    code, text, _server = run(GROQ, *answers, *second_task())
    assert code == 1 and "S1 not as expected |" in text and "S2 ok |" in text
    assert "result: a task did not run as expected" in text


def test_a_cut_off_reply_is_not_a_success():
    code, text, _server = run(GROQ, answer(text="amber-", finish="length"), *second_task())
    assert code == 1 and "S1 not as expected |" in text and "finish reasons: length=1" in text


# ------------------------------------------------------------------------------------------------- what stops the run
@pytest.mark.parametrize("failure, kind", [(401, "auth"), (403, "auth"), (402, "billing"), (400, "invalid_request"),
                                           (404, "invalid_request"), (TimeoutError(), "timeout"), (408, "timeout")])
def test_a_failure_that_ends_the_run_at_the_first_request(failure, kind):
    code, text, server = run(GEMINI, failure)
    assert code == 3 and len(server.requests) == 1, text
    assert f"stopped early after 1 of 2 tasks: a request failed: {kind}" in text and "S2" not in text
    assert "requests sent: 1 of 6; failed: 1; retries: 0" in text and f"failed calls by kind: {kind}=1" in text


@pytest.mark.parametrize("failure", [429, 500, 503, ConnectionResetError()])
def test_one_failed_request_is_tried_once_more(failure):
    code, text, server = run(GROQ, failure, *first_task(), *second_task()[:2], answer(text="cobalt-7"))
    assert "S1 ok |" in text and "requests sent: 6 of 6; failed: 1; retries: 1" in text, text
    assert len(server.requests) == 6 and code == 3           # the sixth request was the last: the root never answered
    assert "the request cap" in text


def test_a_second_failed_request_stops_the_run():
    code, text, server = run(GROQ, 500, answer(look("alpha")), 500)
    assert code == 3 and len(server.requests) == 3 and "stopped early after 1 of 2 tasks: a second request failed" in text


def test_two_failures_in_a_row_stop_the_run():
    code, text, server = run(GROQ, 429, 429)
    assert code == 3 and len(server.requests) == 2 and "a second request failed" in text


def test_a_reply_longer_than_the_limit_stops_the_run():
    long = {"prompt_tokens": 100, "completion_tokens": 1025, "total_tokens": 1125}
    code, text, server = run(GROQ, answer(look("alpha"), usage=long), answer(text="amber-42"))
    assert code == 3 and len(server.requests) == 1 and "a reply was longer than the output limit" in text


def test_thinking_counted_only_in_the_total_is_output_too():
    hidden = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 2000}
    code, text, server = run(GEMINI, answer(look("alpha"), usage=hidden), answer(text="amber-42"))
    assert code == 3 and len(server.requests) == 1 and "output 1900" in text


def test_a_reply_at_the_limit_goes_on():
    full = {"prompt_tokens": 100, "completion_tokens": 1024, "total_tokens": 1124}
    code, text, _server = run(GROQ, answer(look("alpha"), usage=full), answer(text="amber-42"), *second_task())
    assert code == 0, text


def test_no_seventh_request_is_sent():
    wasted = [answer(look("alpha", str(n))) for n in range(1, 3)]
    code, text, server = run(GROQ, *wasted, answer(text="amber-42"), *second_task())
    assert len(server.requests) == 6 and code == 3 and "the request cap" in text and "requests sent: 6 of 6" in text


def test_a_reply_that_reports_no_usage_is_not_used():
    code, text, server = run(GROQ, answer(look("alpha"), usage=None), answer(text="amber-42", usage=None),
                             answer(text="x", usage=None))
    assert code == 1 and "tokens_unreported" in text and "requests with no usage reported: 2" in text
    assert len(server.requests) == 2                          # one for each task: neither reply was acted on


# ----------------------------------------------------------------------------------------------- when nothing is sent
def refused(environ, env_file=None, provider=GROQ):
    code, text, server = run(provider, environ=environ, env_file=env_file)
    assert code == 2 and server.requests == [] and text.startswith("not run: ") and text.endswith("Nothing was sent.")
    return text


@pytest.mark.parametrize("environ", [{}, {"HERMES_LIVE_EVAL": "0"}, {"HERMES_LIVE_EVAL": "yes"}])
def test_it_has_to_be_switched_on(environ):
    assert "set HERMES_LIVE_EVAL=1" in refused({**environ, "GROQ_API_KEY": SECRET})


@pytest.mark.parametrize("name", ["CI", "GITHUB_ACTIONS"])
def test_it_never_runs_in_ci(name):
    assert "never made there" in refused({**ON, "GROQ_API_KEY": SECRET, name: "true"})


def test_each_provider_needs_its_own_key():
    assert "GEMINI_API_KEY is not set" in refused({**ON, "GROQ_API_KEY": SECRET}, provider=GEMINI)
    assert "GROQ_API_KEY is not set" in refused({**ON, "GEMINI_API_KEY": SECRET})
    assert "GROQ_API_KEY is not set" in refused({**ON, "GROQ_API_KEY": "   "})


@pytest.mark.parametrize("value", [SECRET + " x", SECRET + "é"])
def test_a_key_that_is_not_plain_is_refused_without_being_shown(value):
    assert "not a plain key" in refused({**ON, "GROQ_API_KEY": value})


@pytest.mark.parametrize("written", ["{key}", '"{key}"', "'{key}'", "  {key}  "])
def test_the_key_from_a_file(tmp_path, written):
    env_file = tmp_path / "keys.env"
    lines = ["# c", "OTHER=1", "=".join([GEMINI.key_variable, "not-this-one"]),
             "export " + "=".join([GROQ.key_variable, written.format(key=SECRET)])]
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    code, _text, server = run(GROQ, *first_task(), *second_task(), environ=ON, env_file=env_file)
    assert code == 0 and server.requests[0][3]["Authorization"] == "Bearer " + SECRET


def test_a_named_file_is_used_and_not_the_environment(tmp_path):
    env_file = tmp_path / "keys.env"
    env_file.write_text("GROQ_API_KEY=\n", encoding="utf-8")
    assert "GROQ_API_KEY is not set" in refused({**ON, "GROQ_API_KEY": SECRET}, env_file)


@pytest.mark.parametrize("content", [None, b"\xff\xfe GROQ"])
def test_a_file_that_can_not_be_read(tmp_path, content):
    env_file = tmp_path / "keys.env"
    if content is not None:
        env_file.write_bytes(content)
    assert "the env file could not be read" in refused(ON, env_file)


@pytest.mark.parametrize("argv", [[], ["--provider", "claude"], ["--provider", "groq", "--key", "x"],
                                  ["--prov", "groq"]])
def test_wrong_arguments_send_nothing(argv, capsys):
    server = Provider()
    with pytest.raises(SystemExit) as stopped:
        main(argv, environ={**ON, "GROQ_API_KEY": SECRET}, connect=server)
    assert stopped.value.code == 2 and server.requests == []


# ------------------------------------------------------------------------------------------------------------ limits
def test_the_limits_are_those_of_the_design():
    assert (runner.MAX_REQUESTS, runner.MAX_FAILED, runner.MAX_TOKENS, runner.TIMEOUT_S) == (6, 2, 1024, 30.0)
    assert (runner.BUDGET.max_tokens, runner.BUDGET.max_steps, runner.BUDGET.max_tool_calls,
            runner.BUDGET.max_seconds) == (20_000, 8, 8, 90.0)
    assert (runner.LIMITS.max_steps, runner.LIMITS.max_tool_calls, runner.LIMITS.max_seconds) == (8, 8, 90.0)
    assert (runner.POLICY.max_depth, runner.POLICY.max_nodes, runner.POLICY.max_children, runner.POLICY.child_retries,
            runner.POLICY.child_tools) == (1, 2, 1, 0, frozenset({"look"}))
    assert (runner.EXECUTION.model_retries, runner.EXECUTION.tool_retries, runner.EXECUTION.read_only_tools) == (
        1, 0, frozenset({"look"}))
    assert runner.MODELS == {"groq": "openai/gpt-oss-20b", "gemini": "gemini-3.5-flash-lite"}
