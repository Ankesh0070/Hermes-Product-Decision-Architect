"""The ledger: signatures (RT15), cycles and duplicates (RT16), the limits of a tree, and the only moves a task can make."""
import pytest

from hermes_agent import RunResult, Stop, TraceStep
from hermes_agent.execution import CallRecord
from hermes_agent.tasktree import (SPAWN_REFUSALS, AttemptRecord, Ledger, LedgerError, RecursionPolicy, TaskState, attempt_record,
                                   signature)

TASK = "Summarise the open tickets"


def ledger(root="root task", **policy):
    return Ledger(RecursionPolicy(**policy), signature(root))


def failed_model(n=1):
    return AttemptRecord(n, Stop.ERROR, "model_failed", steps=1)


# ------------------------------------------------------------------------------------------------ signatures
@pytest.mark.parametrize("variant", [
    "summarise the open tickets",
    "  SUMMARISE   the\topen\n\ntickets  ",
    "Summarise the open tic\u200bkets",                 # zero-width space
    "Summarise\u00ad the open tickets\ufeff",           # soft hyphen, byte order mark
    "\u202eSummarise the open tickets",                 # bidirectional override
    "Ｓummarise the open tickets",                      # full-width S
    "Summarise\u00a0the open tickets",                  # no-break space
])
def test_near_exact_repeats_have_one_signature(variant):
    assert signature(variant) == signature(TASK)


@pytest.mark.parametrize("variant", [
    "Summarise the closed tickets",
    "Give me a summary of the open tickets",            # reworded: not detected, and not what ends a tree
    "Summarise the open tickets.",
    "Summarise the open tic\u200ckets",                 # ZWNJ and ZWJ are spelling in some scripts: kept, a stated limit
    "Summarise the open tic\u200dkets",
    "Summаrise the open tickets",                       # a Cyrillic look-alike letter
])
def test_what_is_not_the_same_task(variant):
    assert signature(variant) != signature(TASK)


@pytest.mark.parametrize("nothing", [None, 7, b"task", "", "   \n\t ", "\u200b\u00ad"])
def test_no_text_has_no_signature(nothing):
    assert signature(nothing) == ""


def test_a_signature_is_a_hash_and_a_lone_surrogate_does_not_raise():
    assert len(signature(TASK)) == 64 and int(signature(TASK), 16) >= 0
    assert signature("a \ud800 b") and signature("a \ud800 b") != signature("a b")


# ------------------------------------------------------------------------------------------------ cycles and duplicates
def test_a_task_can_not_start_itself_or_an_ancestor():
    book = ledger("do the job", max_depth=3, max_nodes=10)
    assert book.refusal(1, signature("DO  the job")) == "cycle"
    child = book.start(1, signature("part one"))
    assert book.refusal(child.node, signature("part one")) == "cycle"
    assert book.refusal(child.node, signature("do the job")) == "cycle"
    grandchild = book.start(child.node, signature("detail"))
    assert [book.refusal(grandchild.node, signature(t)) for t in ("do the job", "part one", "detail")] == ["cycle"] * 3


@pytest.mark.parametrize("ending", TaskState.ENDED)
def test_a_task_that_was_started_is_a_duplicate_however_it_ended(ending):
    book = ledger(max_depth=2, max_children=8, max_nodes=10)
    first = book.start(1, signature("part one"))
    book.finish(first.node, ending, "x")
    assert book.refusal(1, signature("part one")) == "duplicate"


def test_a_task_in_another_branch_is_a_duplicate_too():
    book = ledger(max_depth=2, max_nodes=10)
    left = book.start(1, signature("left"))
    leaf = book.start(left.node, signature("shared"))
    book.finish(leaf.node, TaskState.SUCCEEDED)
    book.finish(left.node, TaskState.SUCCEEDED)
    right = book.start(1, signature("right"))
    assert book.refusal(right.node, signature("shared")) == "duplicate"


def test_a_refused_request_does_not_make_the_next_one_a_duplicate():
    book = ledger()
    book.refuse(1, signature("part one"), "tree_budget")
    assert book.refusal(1, signature("part one")) == ""


def test_tasks_without_text_are_never_compared():
    book = ledger(root="")
    book.start(1, "")
    assert book.refusal(1, "") == ""


# ------------------------------------------------------------------------------------------------ the limits of a tree
def test_depth():
    book = ledger(max_depth=1)
    child = book.start(1, signature("a"))
    assert (book.get(1).depth, child.depth) == (0, 1)
    assert book.refusal(child.node, signature("b")) == "depth"


def test_started_tasks_include_the_root_and_not_the_refused():
    book = ledger(max_nodes=3, max_children=8)
    for reason in SPAWN_REFUSALS:
        book.refuse(1, signature(reason), reason)
    assert book.started == 1
    book.start(1, signature("a"))
    book.start(1, signature("b"))
    assert book.started == 3 and book.refusal(1, signature("c")) == "nodes"


def test_children_are_counted_per_task():
    book = ledger(max_depth=2, max_children=2, max_nodes=20)
    first = book.start(1, signature("a"))
    book.refuse(1, signature("x"), "tree_budget")
    for part in ("a1", "a2"):
        book.finish(book.start(first.node, signature(part)).node, TaskState.SUCCEEDED)
    assert book.refusal(first.node, signature("a3")) == "children"
    assert book.refusal(1, signature("b")) == ""
    book.start(1, signature("b"))
    assert book.refusal(1, signature("c")) == "children"


def test_the_first_rule_that_fails_is_the_one_reported():
    book = ledger("root", max_depth=1, max_nodes=2, max_children=1)
    child = book.start(1, signature("a"))
    assert book.refusal(child.node, signature("a")) == "depth"
    assert book.refusal(1, signature("root")) == "nodes"
    wide = ledger("root", max_nodes=10, max_children=1)
    wide.start(1, signature("a"))
    assert wide.refusal(1, signature("root")) == "children"
    assert ledger("root").refusal(1, signature("root")) == "cycle"                  # a cycle is also a repeat: called a cycle


def test_start_applies_the_rules_and_changes_nothing_when_it_refuses():
    book = ledger("root")
    before = book.records()
    with pytest.raises(LedgerError, match="cycle"):
        book.start(1, signature("root"))
    assert book.records() == before


# ------------------------------------------------------------------------------------------------ the only moves
def test_tasks_are_numbered_in_the_order_asked_for():
    book = ledger(max_nodes=10)
    book.refuse(1, "", "tree_budget")
    book.start(1, signature("a"))
    assert [(t.node, t.parent, t.depth, t.state, t.reason) for t in book.records()] == [
        (1, None, 0, "running", ""), (2, 1, 1, "refused", "tree_budget"), (3, 1, 1, "running", "")]


@pytest.mark.parametrize("state", [TaskState.RUNNING, TaskState.REFUSED, "done", ""])
def test_a_started_task_can_not_end_any_other_way(state):
    with pytest.raises(LedgerError):
        ledger().finish(1, state)


@pytest.mark.parametrize("ending", TaskState.ENDED)
def test_an_ended_task_is_final(ending):
    book = ledger()
    book.finish(1, ending)
    for move in (lambda: book.finish(1, TaskState.SUCCEEDED), lambda: book.start(1, "a"), lambda: book.refuse(1, "a", "depth"),
                 lambda: book.refusal(1, "a")):
        with pytest.raises(LedgerError):
            move()
    assert book.get(1).state == ending


def test_a_refused_task_never_moves():
    book = ledger()
    refused = book.refuse(1, "a", "depth")
    for move in (lambda: book.finish(refused.node, TaskState.SUCCEEDED), lambda: book.retry(refused.node),
                 lambda: book.start(refused.node, "b")):
        with pytest.raises(LedgerError):
            move()


def test_only_a_known_reason_refuses():
    with pytest.raises(LedgerError):
        ledger().refuse(1, "a", "because")


def test_a_parent_can_not_end_before_its_children():
    book = ledger()
    book.start(1, signature("a"))
    with pytest.raises(LedgerError):
        book.finish(1, TaskState.FAILED)


@pytest.mark.parametrize("child_end", [s for s in TaskState.ENDED if s != TaskState.SUCCEEDED] + [TaskState.REFUSED])
def test_a_parent_can_not_succeed_over_a_child_that_did_not(child_end):
    book = ledger()
    if child_end == TaskState.REFUSED:
        book.refuse(1, "a", "tree_budget")
    else:
        book.finish(book.start(1, "a").node, child_end)
    with pytest.raises(LedgerError):
        book.finish(1, TaskState.SUCCEEDED)
    book.finish(1, TaskState.INCOMPLETE, "incomplete")


@pytest.mark.parametrize("node", [0, 2, -1, True, "1", None])
def test_there_is_no_other_task(node):
    with pytest.raises(LedgerError):
        ledger().get(node)


def test_attempts_are_numbered_in_order():
    book = ledger()
    with pytest.raises(LedgerError):
        book.finish(1, TaskState.FAILED, "model_failed", failed_model(2))
    assert book.get(1).state == TaskState.RUNNING and book.get(1).attempts == ()


# ------------------------------------------------------------------------------------------------ retry
def failed_child(retries=1, reason="model_failed", attempt=None):
    book = ledger(child_retries=retries, max_depth=2, max_nodes=10)
    child = book.start(1, signature("a"))
    book.finish(child.node, TaskState.FAILED, reason, attempt or failed_model())
    return book, child.node


def test_a_child_whose_model_call_failed_is_tried_again_on_the_same_task():
    book, node = failed_child(retries=2)
    for n in (2, 3):
        assert book.can_retry(node)
        assert book.retry(node).state == TaskState.RUNNING
        book.finish(node, TaskState.FAILED, "model_failed", failed_model(n))
    assert not book.can_retry(node) and len(book.get(node).attempts) == 3 and book.started == 2
    with pytest.raises(LedgerError):
        book.retry(node)


@pytest.mark.parametrize("retries, reason, attempt", [
    (0, "model_failed", None),
    (1, "tree_steps", None),                                                # the checkpoint's word, not the model's failure
    (1, "tool_failed", AttemptRecord(1, Stop.ERROR, "tool_failed")),
    (1, "model_failed", AttemptRecord(1, Stop.BUDGET, "model_failed")),
    (1, "model_failed", AttemptRecord(1, Stop.ERROR, "bad_turn")),          # the word given and the run disagree
    (1, "task_flagged", AttemptRecord(1, Stop.REFUSED, "task_flagged")),
])
def test_nothing_else_is_tried_again(retries, reason, attempt):
    book, node = failed_child(retries, reason, attempt)
    assert not book.can_retry(node)


@pytest.mark.parametrize("ending", [s for s in TaskState.ENDED if s != TaskState.FAILED])
def test_only_a_failed_task_is_tried_again(ending):
    book = ledger(child_retries=2)
    child = book.start(1, "a")
    book.finish(child.node, ending, "model_failed", failed_model())
    assert not book.can_retry(child.node)


def test_the_root_and_a_task_without_an_attempt_are_not_tried_again():
    book = ledger(child_retries=2)
    bare = book.start(1, "a")
    book.finish(bare.node, TaskState.FAILED, "model_failed")
    assert not book.can_retry(bare.node)
    alone = ledger(child_retries=2)                                         # no child: nothing else stands in the way
    alone.finish(1, TaskState.FAILED, "model_failed", failed_model())
    assert not alone.can_retry(1)


def test_a_child_that_started_a_child_is_not_tried_again_but_a_refused_request_does_not_count():
    for started, expected in ((True, False), (False, True)):
        book = ledger(child_retries=1, max_depth=2, max_nodes=10)
        child = book.start(1, "a")
        if started:
            book.finish(book.start(child.node, "b").node, TaskState.SUCCEEDED)
        else:
            book.refuse(child.node, "b", "tree_budget")
        book.finish(child.node, TaskState.FAILED, "model_failed", failed_model())
        assert book.can_retry(child.node) is expected


def test_no_retry_once_the_parent_has_ended():
    book, node = failed_child()
    book.finish(1, TaskState.FAILED, "x")
    assert not book.can_retry(node)


# ------------------------------------------------------------------------------------------------ what is kept
def test_the_ledger_keeps_no_text():
    marker = "quarterly-figures-marker"
    result = RunResult("the answer " + marker, Stop.DONE, "", 2, 1, (TraceStep(1, "model", "", "ok", 9, 0.1),),
                       call_records=(CallRecord(1, 0, "lookup", 1, "done"),))
    book = ledger(marker)
    child = book.start(1, signature(marker + " again"))
    book.finish(child.node, TaskState.SUCCEEDED, "", attempt_record(1, result))
    kept = book.get(child.node).attempts[0]
    assert (kept.stop, kept.steps, kept.tool_calls, len(kept.trace), len(kept.call_records)) == ("done", 2, 1, 1, 1)
    assert marker not in repr(book.records())


def test_records_handed_out_do_not_change_under_the_reader():
    book = ledger()
    before = book.records()
    book.finish(1, TaskState.SUCCEEDED)
    assert before[0].state == TaskState.RUNNING and book.records()[0].state == TaskState.SUCCEEDED
