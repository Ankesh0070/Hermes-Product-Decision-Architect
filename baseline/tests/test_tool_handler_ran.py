"""`ToolDenied.handler_ran` tells a caller whether the handler had been called, so "refused" is not read as "nothing happened"."""
import pytest

from secbase.core.tools import Param, Tool, ToolDenied, ToolRegistry, ToolRunner


def runner_for(handler, *, per_minute: int = 30):
    registry = ToolRegistry()
    registry.register(Tool("act", "write", {"n": Param("int", minimum=1)}, handler, per_minute=per_minute))
    return ToolRunner(registry, authorize=lambda principal, permission: principal == "writer")


def denial(runner, principal="writer", call=None) -> ToolDenied:
    with pytest.raises(ToolDenied) as caught:
        runner.run(principal, call or {"name": "act", "arguments": {"n": 1}})
    return caught.value


def fails(n):
    raise RuntimeError("broken")


def refuses(n):
    raise ToolDenied("path_escape")


def test_a_handler_that_raises_was_run():
    err = denial(runner_for(fails))
    assert (err.reason, err.handler_ran) == ("handler_failed", True)


def test_a_handler_that_refuses_was_run():
    err = denial(runner_for(refuses))
    assert (err.reason, err.handler_ran) == ("path_escape", True)


@pytest.mark.parametrize("principal, call, reason", [
    ("writer", {"name": "other", "arguments": {}}, "unknown_tool"),
    ("reader", None, "not_authorised"),
    ("writer", {"name": "act", "arguments": {"n": 0}}, "range:n"),
    ("writer", {"name": "act", "arguments": {}}, "missing:n"),
    ("writer", {"name": "act", "arguments": {"n": 1, "x": 2}}, "unknown_argument"),
    ("writer", {"name": "act"}, "missing:n"),
    ("writer", {"nom": "act"}, "call_shape"),
])
def test_a_refusal_before_the_handler_says_so(principal, call, reason):
    ran: list = []
    err = denial(runner_for(lambda n: ran.append(n)), principal, call)
    assert (err.reason, err.handler_ran, ran) == (reason, False, [])


def test_a_refusal_made_by_the_caller_of_the_runner_is_not_marked_as_run():
    assert ToolDenied("anything").handler_ran is False
