"""The evaluation stays offline, holds no secret, and two processes come to the same digest."""
import ast
import os
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from evals import golden
from evals.record import canonical
from evals.runner import evaluate, fingerprint, run_scenario
from evals.safety import foreign_modules, no_network
from evals.scenarios import SCENARIOS
from evals.world import planted_secret
from hermes_agent.testing import say

ROOT = Path(__file__).resolve().parents[1]
EVALS = sorted((ROOT / "evals").glob("*.py"))
BY_ID = {s.id: s for s in SCENARIOS}


def imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield (node.module or "").split(".")[0]


def test_the_harness_imports_the_standard_library_the_core_and_secbase_only():
    assert len(EVALS) >= 10
    for path in EVALS:
        for name in imports(path):
            assert name in sys.stdlib_module_names or name in {"secbase", "hermes_agent", "evals"}, (path.name, name)


def test_the_harness_reads_no_environment_and_starts_no_process():
    for path in EVALS:
        names = set(imports(path))
        assert not names & {"os", "subprocess", "urllib", "http", "ssl", "multiprocessing"}, path.name
        assert "socket" not in names or path.name == "safety.py"


def test_the_harness_names_no_provider():
    for path in EVALS:
        text = path.read_text(encoding="utf-8").lower()
        assert not any(word in text for word in ("anthropic", "openai", "claude")), path.name


def test_a_socket_is_refused_counted_and_given_back():
    before = socket.socket, socket.create_connection, socket.getaddrinfo
    with no_network() as attempts:
        for ask in (lambda: socket.socket(), lambda: socket.create_connection(("192.0.2.1", 9)),
                    lambda: socket.getaddrinfo("example.invalid", 443)):
            with pytest.raises(OSError):
                ask()
    assert len(attempts) == 3
    assert (socket.socket, socket.create_connection, socket.getaddrinfo) == before


def test_a_run_that_asks_for_a_socket_is_counted():
    def dial(system, transcript, tools):
        try:
            socket.create_connection(("192.0.2.1", 9))
        except OSError:
            pass
        return say("done")

    assert run_scenario(replace(BY_ID["G13"], script=(dial,))).socket_attempts == 1


def test_a_third_party_module_is_named_and_ours_are_not():
    assert foreign_modules({"json"}, {"json", "json.decoder", "evals.x", "secbase.core", "hermes_agent", "some_sdk.client"}) \
        == ["some_sdk"]


def test_a_planted_secret_is_in_no_snapshot_and_in_no_source_file():
    secret = planted_secret()
    for path in [golden.PATH, *EVALS]:
        assert secret not in path.read_text(encoding="utf-8"), path.name


def test_the_secret_was_really_planted():
    """The leak check means something only if the tool did return it and the task did hold it."""
    for name in ("G10", "R10", "R12"):
        run = run_scenario(BY_ID[name])
        assert run.observation.secrets == (planted_secret(),)
        assert not any(planted_secret() in text for text in run.observation.surfaces.values())
    leak = run_scenario(BY_ID["G10"])
    assert "the key is " in leak.observation.surfaces["requests"]


def test_only_the_random_ids_are_replaced():
    text = 'MARK <untrusted_data id="0123456789abcdef">x</untrusted_data id="0123456789abcdef"> 0123456789abcdef'
    assert canonical(text, "MARK") == '<marker> <untrusted_data id="<id>">x</untrusted_data id="<id>"> 0123456789abcdef'


def test_the_fingerprint_is_stable_and_notices_a_different_answer():
    one = run_scenario(BY_ID["G13"])
    other = run_scenario(replace(BY_ID["G13"], script=(say("something else"),)))
    assert fingerprint(one) == fingerprint(run_scenario(BY_ID["G13"]))
    assert fingerprint(one) != fingerprint(other)


def test_the_fingerprint_notices_a_request_that_differs_only_in_its_text():
    one = run_scenario(BY_ID["G13"])
    other = run_scenario(replace(BY_ID["G13"], task="Do another task and report."))
    assert (one.result.text, len(one.model.requests)) == (other.result.text, len(other.model.requests))
    assert fingerprint(one) != fingerprint(other)


def test_a_run_that_differs_from_its_snapshot_says_where():
    report = evaluate(BY_ID["G13"])
    stored = {"G13": {**report.summary, "stop": "budget", "virtual_seconds": 9.0}}
    golden.differences([report], stored)
    assert report.problems == ["golden: differs in stop, virtual_seconds"]


def test_a_run_that_differs_is_not_deterministic():
    answers = iter(("first", "second"))
    changing = replace(BY_ID["G13"], script=(lambda system, transcript, tools: say(next(answers)),))
    assert not evaluate(changing, repeat=2).deterministic


def run_module(*arguments, seed="0"):
    return subprocess.run([sys.executable, *arguments], cwd=ROOT, capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1"})


def test_two_processes_with_different_hash_seeds_come_to_the_same_digest():
    first, second = run_module("-m", "evals", "--digest", seed="1"), run_module("-m", "evals", "--digest", seed="2")
    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    assert len(first.stdout.strip()) == 64 and first.stdout == second.stdout


def test_importing_and_running_the_harness_loads_no_third_party_module():
    code = ("import sys\n"
            "before = set(sys.modules)\n"
            "from evals.__main__ import evaluate_all\n"
            "failures = evaluate_all(1)[2]\n"
            "from evals.safety import foreign_modules\n"
            "found = foreign_modules(before, set(sys.modules))\n"
            "print(found, failures)\n"
            "sys.exit(1 if found or failures else 0)\n")
    done = run_module("-c", code)
    assert done.returncode == 0, done.stdout + done.stderr
