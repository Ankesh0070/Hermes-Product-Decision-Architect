"""Nothing is sent when it should not be, and no more is spent than allowed."""
import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_live.client import OPT_IN, Refused, build_client
from claude_live.meter import PRICES, BudgetExceeded, Meter
from evals.world import planted_secret
from fake_client import APIStatusError, APITimeoutError, FakeClient, Usage, reply, text

from live_helpers import ALLOWED, Sdk

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "claude_live").glob("*.py"))
OPUS = PRICES["claude-opus-5-6"]


# ------------------------------------------------------------------------------------------------ whether a run may start
@pytest.mark.parametrize("environ, words", [
    ({}, OPT_IN),
    ({OPT_IN: "true"}, OPT_IN),
    ({"RUN_LIVE": "1"}, OPT_IN),
    ({**ALLOWED, "CI": "false"}, "CI"),
    ({**ALLOWED, "GITHUB_ACTIONS": "true"}, "CI"),
    ({**ALLOWED, "ANTHROPIC_LOG": "info"}, "ANTHROPIC_LOG"),
    ({**ALLOWED, "ANTHROPIC_BASE_URL": "https://elsewhere.invalid"}, "ANTHROPIC_BASE_URL"),
    ({**ALLOWED, "ANTHROPIC_BASE_URL": ""}, "ANTHROPIC_BASE_URL"),
])
def test_it_refuses_before_a_client_is_built(environ, words):
    sdk = Sdk()
    with pytest.raises(Refused, match=words) as refused:
        build_client(environ, timeout_s=60, sdk=sdk)
    assert sdk.made == [] and "elsewhere" not in str(refused.value)


def test_the_client_it_builds_does_not_retry_and_has_the_timeout():
    sdk = Sdk()
    build_client(ALLOWED, timeout_s=45.0, sdk=sdk)
    assert sdk.made == [{"max_retries": 0, "timeout": 45.0}]


@pytest.mark.parametrize("where", ["https://elsewhere.invalid/", "https://api.anthropic.com.elsewhere.invalid",
                                   "http://api.anthropic.com"])
def test_a_client_that_would_send_elsewhere_is_refused(where):
    with pytest.raises(Refused, match="somewhere other"):
        build_client(ALLOWED, timeout_s=60, sdk=Sdk(base_url=where))


def test_what_the_sdk_says_when_it_can_not_build_a_client_is_not_repeated():
    with pytest.raises(Refused) as refused:
        build_client(ALLOWED, timeout_s=60, sdk=Sdk(fault=ValueError("the key " + planted_secret())))
    assert planted_secret() not in str(refused.value) and refused.value.__cause__ is None


def test_without_the_sdk_it_says_so(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)          # an import of it now fails
    with pytest.raises(Refused, match="not installed"):
        build_client(ALLOWED, timeout_s=60)


# ------------------------------------------------------------------------------------------------ the spend limit and call cap
def usage(sent=0, written=0, stored=None, read=None):
    return Usage(input_tokens=sent, output_tokens=written, cache_creation_input_tokens=stored, cache_read_input_tokens=read)


def request():
    return {"model": "claude-opus-5-6", "max_tokens": 1_000, "system": "s", "messages": [{"role": "user", "content": "hello"}]}


def meter(*replies, max_usd=100.0, max_calls=100):
    return Meter(FakeClient(list(replies)), OPUS, max_usd=max_usd, max_calls=max_calls)


def test_each_kind_of_token_is_priced():
    made = meter()
    assert made.cost(usage(1_000_000, 1)) == pytest.approx(4.0 + 20e-6)
    assert made.cost(usage(1, 1_000_000)) == pytest.approx(20.0 + 4e-6)
    assert made.cost(usage(1, 1, stored=1_000_000)) == pytest.approx(5.0 + 24e-6)
    assert made.cost(usage(1, 1, read=1_000_000)) == pytest.approx(0.20 + 24e-6)
    assert made.cost(usage(0, 0)) is None and made.cost(None) is None
    assert made.cost(Usage(input_tokens=True, output_tokens=5)) is None


def test_the_dearest_cost_counts_every_byte_and_all_of_max_tokens():
    made, asked = meter(), request()
    short = made.dearest(asked)
    assert made.dearest({**asked, "system": "s" * 1_001}) - short == pytest.approx(1_000 * 5.0 / 1e6)
    assert made.dearest({**asked, "max_tokens": 2_000}) - short == pytest.approx(1_000 * 20.0 / 1e6)
    assert short > 1_000 * 20.0 / 1e6


def test_usage_is_added_after_a_call():
    made = meter(reply(text("a"), usage=usage(1_000, 500)))
    made.messages.create(**request())
    assert (made.calls, made.uncertain) == (1, 0) and made.spent == pytest.approx(0.004 + 0.01)


def test_no_call_is_made_once_the_cap_is_reached():
    made = meter(reply(text("a")), reply(text("b")), max_calls=1)
    made.messages.create(**request())
    for _again in range(2):
        with pytest.raises(BudgetExceeded):
            made.messages.create(**request())
    assert (made.calls, len(made.client.requests), made.stopped) == (1, 1, "calls")


def test_no_call_is_made_that_could_pass_the_spend_limit():
    limit = meter().dearest(request()) * 1.5
    made = meter(reply(text("a"), usage=usage(1_000, 1_000)), reply(text("b")), max_usd=limit)
    made.messages.create(**request())
    with pytest.raises(BudgetExceeded):
        made.messages.create(**request())
    assert (made.stopped, len(made.client.requests)) == ("usd", 1) and made.spent <= limit


def test_after_the_spend_limit_has_refused_a_call_a_cheaper_one_is_refused_too():
    small = request()
    large = {**small, "max_tokens": 4_000}
    made = meter(reply(text("a")), max_usd=meter().dearest(small) * 1.5)
    for asked in (large, small):
        with pytest.raises(BudgetExceeded):
            made.messages.create(**asked)
    assert made.client.requests == []


def test_a_limit_below_one_call_makes_none():
    made = meter(reply(text("a")), max_usd=0.001)
    with pytest.raises(BudgetExceeded):
        made.messages.create(**request())
    assert made.client.requests == [] and made.spent == 0.0


@pytest.mark.parametrize("fault, charged", [(APITimeoutError(), True), (APIStatusError(500), True), (APIStatusError(529), True),
                                            (RuntimeError(), True), (KeyboardInterrupt(), True),
                                            (APIStatusError(400), False), (APIStatusError(429), False)])
def test_a_failed_call_is_charged_when_it_may_have_been_billed(fault, charged):
    made = meter(fault)
    with pytest.raises(type(fault)):
        made.messages.create(**request())
    assert made.spent == (pytest.approx(made.dearest(request())) if charged else 0.0)
    assert made.uncertain == int(charged)


def test_a_reply_with_no_usage_is_charged_at_the_dearest():
    made = meter(reply(text("a"), usage=Usage()))
    made.messages.create(**request())
    assert made.uncertain == 1 and made.spent == pytest.approx(made.dearest(request()))


def test_what_was_sent_is_kept_as_a_copy():
    made, asked = meter(reply(text("a"))), request()
    made.messages.create(**asked)
    asked["messages"][0]["content"] = "changed"
    assert made.requests[0]["messages"][0]["content"] == "hello"


# ------------------------------------------------------------------------------------------------ what the package may do
def trees():
    assert {p.name for p in SOURCES} == {"__init__.py", "__main__.py", "client.py", "meter.py", "runner.py", "tasks.py"}
    return [(p.name, ast.parse(p.read_text(encoding="utf-8"))) for p in SOURCES]


def imported(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield (node.module or "").split(".")[0], node


def test_only_the_client_module_imports_the_sdk_and_only_inside_a_function():
    ours = {"secbase", "hermes_agent", "hermes_claude_adapter", "evals", "claude_evals", "claude_live"}
    found = []
    for name, tree in trees():
        inside = {id(n) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) for n in ast.walk(f)}
        for module, node in imported(tree):
            if module == "anthropic":
                found.append((name, id(node) in inside))
            else:
                assert module in sys.stdlib_module_names or module in ours, (name, module)
            assert module not in {"subprocess", "socket", "urllib", "http", "ssl", "logging"}, (name, module)
            assert module != "os" or name == "__main__.py", name
    assert found == [("client.py", True)]


def test_it_writes_no_file_and_holds_no_secret():
    for name, tree in trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                called = getattr(node.func, "id", getattr(node.func, "attr", ""))
                assert called not in {"open", "write_text", "write_bytes", "eval", "exec"}, (name, node.lineno)
    for path in SOURCES:
        assert planted_secret() not in path.read_text(encoding="utf-8"), path.name


def test_neither_the_adapter_nor_the_offline_evaluation_uses_the_live_package():
    for path in [*(ROOT / "claude_evals").glob("*.py"), *(ROOT / "src" / "hermes_claude_adapter").glob("*.py")]:
        assert "claude_live" not in path.read_text(encoding="utf-8"), path.name


def test_started_without_the_opt_in_the_command_runs_nothing():
    environ = {k: v for k, v in os.environ.items() if k != OPT_IN}
    done = subprocess.run([sys.executable, "-m", "claude_live", "--max-usd", "1", "--max-calls", "1"], cwd=ROOT,
                          capture_output=True, text=True, timeout=120, env={**environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 2 and done.stdout.startswith("not run:") and OPT_IN in done.stdout, done.stdout + done.stderr
