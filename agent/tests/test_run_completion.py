"""A run is `completed` only when every write it needed was sent and verified, and the answer says no more than the journal does.

Offline: the scripted model and the fake store of test_write_truth. `put` can be read back, `send` has only a receipt, `fire`
has neither.
"""
import pytest
from test_write_truth import DONE, App, Store, claim, one, plan, put

from hermes_agent import Completion, MemoryJournal, Stop, WriteState
from hermes_agent.effects import completion, standing
from hermes_agent.testing import ScriptedApprover, call, say, step_fixed, step_tool, use

S = WriteState
NOT_SENT = "Nothing was changed, saved or sent in this run."


def fixed(step_id="s1", text="hello", **more):
    return step_fixed(step_id, "put", key="a", text=text, **more)


def states(result):
    return [(e.current_state, e.error_class) for e in result.verification.entries]


def not_completed(result):
    assert result.completion != Completion.COMPLETED and not result.ok


# ------------------------------------------------------------------------------------- 1. a write that was needed and not sent
def test_a_write_step_that_made_no_write_is_not_completed():
    app = App(plan(step_tool("s1", "put"), step_tool("s2", "get", after=("s1",))), "I saved the note.", DONE, planned=True)
    result = app.run()
    assert app.store.puts == [] and result.completion == Completion.FAILED and not result.ok
    assert dict(result.outcomes) == {"s1": "not_written", "s2": "skipped"}
    assert "Step 1 was not completed: nothing was written." in result.text


def test_a_write_step_the_run_never_reached_is_not_completed():
    app = App(plan(step_tool("s1", "get"), step_tool("s2", "put", after=("s1",))), use(call("get")), "read it", DONE,
              planned=True)
    result = app.run()                              # the read is refused (no key), so s2 is skipped and writes nothing
    assert dict(result.outcomes)["s2"] == "skipped" and app.store.puts == []
    not_completed(result)
    assert result.completion == Completion.FAILED


def test_a_step_that_may_read_or_write_is_not_taken_to_need_a_write():
    app = App(plan(step_tool("s1", "get", "put")), use(call("get", key="a")), "nothing to change", DONE, planned=True)
    result = app.run()
    assert result.completion == Completion.NO_WRITE and result.ok


# ------------------------------------------------------------------------------------- 2 to 5. what one write has to show
@pytest.mark.parametrize("tool,state,expected", [("fire", S.UNKNOWN_WRITE, Completion.UNKNOWN),
                                                 ("send", S.ACKNOWLEDGED_UNVERIFIED, Completion.UNCONFIRMED)])
def test_a_write_with_no_read_back_is_not_completed(tool, state, expected):
    result = App(use(call(tool, to="bo")), DONE).run()
    assert one(result).current_state == state and result.completion == expected and not result.ok


def test_a_read_back_that_does_not_find_the_write_is_not_completed():
    result = App(use(put()), DONE, store=Store(put="silent")).run()
    assert one(result).current_state == S.RECONCILIATION_REQUIRED and result.completion == Completion.UNKNOWN
    not_completed(result)


def test_a_read_back_that_passes_completes_the_run():
    app = App(use(put()), DONE)
    result = app.run()
    assert one(result).current_state == S.VERIFIED and one(result).dispatched_at is not None
    assert result.completion == Completion.COMPLETED and result.ok and app.store.gets == ["a"]


# ------------------------------------------------------------------------------------- 6, 7. a run under another
@pytest.mark.parametrize("end,expected", [("failed", Completion.FAILED), ("unknown_write", Completion.UNKNOWN),
                                          ("acknowledged_unverified", Completion.UNCONFIRMED),
                                          ("partially_completed", Completion.PARTIAL),
                                          ("reconciliation_required", Completion.UNKNOWN), ("refused", Completion.FAILED),
                                          ("cancelled", Completion.FAILED), ("", Completion.UNKNOWN)])
def test_a_child_write_that_is_not_verified_keeps_the_parent_from_completing(end, expected):
    journal = MemoryJournal()
    journal.open_run("parent", kind="orchestration")
    journal.open_run("child", kind="task", parent_run_id="parent")
    action = journal.request(intent_key="k", run_id="child", principal_id="p", tool_name="put", operation="update", target="t")
    if end not in ("refused", "cancelled"):
        journal.dispatch(action.action_id)
    if end:
        journal.settle(action.action_id, end)
    journal.close_run("child", stop=Stop.DONE)
    assert journal.close_run("parent", stop=Stop.DONE).completion == expected


# ------------------------------------------------------------------------------------- 8. refused and cancelled
def test_a_denied_write_is_not_completed():
    result = App(plan(fixed()), DONE, planned=True, gate=True, approver=ScriptedApprover(False)).run()
    assert states(result) == [(S.REFUSED, "denied")] and result.completion == Completion.FAILED and not result.ok


def test_a_write_refused_after_the_same_one_was_verified_is_not_hidden():
    app = App(plan(fixed("s1"), fixed("s2", after=("s1",))), DONE, planned=True, gate=True,
              approver=ScriptedApprover(True, False))
    result = app.run()
    assert states(result) == [(S.VERIFIED, ""), (S.REFUSED, "denied")]
    assert result.completion == Completion.FAILED and not result.ok
    assert "Not carried out: “note a” (approval was refused)." in result.text


def test_two_repeats_refused_for_different_reasons_are_both_told():
    app = App(plan(fixed("s1"), fixed("s2", after=("s1",)), fixed("s3", after=("s1",))), DONE, planned=True, gate=True,
              approver=ScriptedApprover(True, True, False))
    result = app.run()
    assert states(result) == [(S.VERIFIED, ""), (S.REFUSED, "already_done"), (S.REFUSED, "denied")]
    assert "Already done and confirmed earlier, not repeated: “note a”." in result.text
    assert "Not carried out: “note a” (approval was refused)." in result.text
    assert result.completion == Completion.FAILED


def test_only_a_refusal_that_a_later_write_made_good_is_left_out():
    journal = MemoryJournal()
    journal.open_run("r")

    def entry(dispatch, **settle):
        action = journal.request(intent_key="k", run_id="r", principal_id="p", tool_name="put", operation="update", target="t")
        if dispatch:
            journal.dispatch(action.action_id)
            if settle["state"] == S.VERIFIED:
                journal.settle(action.action_id, S.ACKNOWLEDGED_UNVERIFIED)
        journal.settle(action.action_id, **settle)

    entry(False, state=S.REFUSED, error_class="precheck")
    entry(True, state=S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))
    entry(False, state=S.REFUSED, error_class="denied")
    assert [(e.current_state, e.error_class) for e in standing(journal.entries("r"))] == [(S.VERIFIED, ""),
                                                                                         (S.REFUSED, "denied")]


def test_a_cancelled_write_is_not_completed():
    stop = []
    app = App(plan(fixed()), DONE, planned=True, gate=True, approver=lambda principal, request: stop.append(1) or True)
    result = app.run(cancel=lambda: bool(stop))
    assert states(result) == [(S.CANCELLED, "cancelled")] and app.store.puts == []
    assert result.completion == Completion.FAILED and not result.ok


# ------------------------------------------------------------------------------------- 9. several writes
def test_one_verified_and_one_unverified_write_is_not_completed():
    result = App(use(put()), use(call("send", to="bo")), DONE).run()
    assert [e.current_state for e in result.verification.entries] == [S.VERIFIED, S.ACKNOWLEDGED_UNVERIFIED]
    assert result.completion == Completion.UNCONFIRMED and not result.ok


def test_several_verified_writes_complete_the_run():
    app = App(use(put()), use(put("b", "there")), DONE)
    result = app.run()
    assert [e.current_state for e in result.verification.entries] == [S.VERIFIED, S.VERIFIED]
    assert result.completion == Completion.COMPLETED and result.ok


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_going_back_to_an_earlier_value_is_not_reported_as_done(mode):
    app = App(use(put(text="A")), use(put(text="B")), use(put(text="A")), DONE, mode=mode)
    result = app.run()
    assert app.store.puts == [("a", "A"), ("a", "B")] and app.store.data["a"] == "B"
    assert states(result) == [(S.VERIFIED, ""), (S.VERIFIED, ""), (S.REFUSED, "not_repeated")]
    assert result.completion == Completion.FAILED and not result.ok
    assert "Not sent again, and it could not be confirmed that it is in place now: “note a”." in result.text
    assert "Already done" not in result.text and app.store.gets == ["a", "a", "a"]


def test_a_repeat_is_called_done_only_after_reading_again():
    app = App(use(put()), use(put()), DONE)
    result = app.run()
    assert states(result) == [(S.VERIFIED, ""), (S.REFUSED, "already_done")]
    assert app.store.gets == ["a", "a"] and len(app.store.puts) == 1 and result.completion == Completion.COMPLETED


def test_a_repeat_that_can_not_be_read_again_is_not_called_done():
    app = App(use(put()), use(put()), DONE, max_probes=1)
    result = app.run()
    assert states(result)[1] == (S.REFUSED, "not_repeated") and "Already done" not in result.text
    not_completed(result)


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_write_this_run_did_not_send_does_not_complete_it(mode):
    store, journal = Store(put="ack_lost", get="crash"), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run()
    store.how_get = "ok"
    result = App(use(put()), DONE, store=store, journal=journal, mode=mode).run()
    assert states(result) == [(S.REFUSED, "in_place")] and len(store.puts) == 1
    assert result.completion == Completion.UNCONFIRMED and not result.ok
    assert "Not sent by this run. A check just now shows it is in place: “note a”." in result.text


@pytest.mark.parametrize("then,reason,expected", [("hello", "in_place", Completion.UNCONFIRMED),
                                                  ("other", "not_repeated", Completion.FAILED)])
def test_a_write_another_run_confirmed_meanwhile_is_read_again(then, reason, expected):
    store, journal = Store(), MemoryJournal()

    def meanwhile(principal, request):
        App(use(put()), DONE, store=store, journal=journal).run()
        store.data["a"] = then
        return True

    app = App(plan(fixed()), DONE, planned=True, gate=True, approver=meanwhile, store=store, journal=journal)
    result = app.run()
    assert states(result) == [(S.REFUSED, reason)] and len(store.puts) == 1
    assert result.completion == expected and not result.ok and "Done and confirmed" not in result.text


def test_the_rows_of_the_two_new_reasons():
    assert completion([(S.REFUSED, "in_place")], run_done=True) == Completion.UNCONFIRMED
    assert completion([(S.VERIFIED, ""), (S.REFUSED, "not_repeated")], run_done=True) == Completion.FAILED


# ------------------------------------------------------------------------------------- 10. a run that only reads
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_run_that_only_reads_is_as_before(mode):
    result = App(use(call("get", key="a")), claim("The note is empty."), mode=mode).run()
    assert result.completion == Completion.NO_WRITE and result.ok and result.stop == Stop.DONE


def test_in_report_mode_an_answer_that_claims_nothing_is_not_touched():
    words = "The note is empty.\nAsk again tomorrow?"
    assert App(use(call("get", key="a")), claim(words), mode="report").run().text == words


# ------------------------------------------------------------------------------------- 11, 12. the model's words
@pytest.mark.parametrize("words", ["I sent it to bo.", "Your note is saved.", "The record was updated.", "All done.",
                                   "The task is completed.", "Note save ho gaya.", "नोट सहेज दिया।"])
@pytest.mark.parametrize("turns,store", [((), Store()), ((use(call("send", to="bo")),), Store()),
                                         ((use(put()),), Store(put="silent"))])
def test_report_mode_never_delivers_a_claim_the_journal_does_not_back(words, turns, store):
    result = App(*turns, say(words), mode="report", store=Store(put=store.how_put)).run()
    assert words not in result.text and result.completion != Completion.COMPLETED


def test_report_mode_keeps_what_claims_nothing_beside_the_truth():
    result = App(use(call("get", key="a")), say("The note is empty. I saved it."), mode="report").run()
    assert result.text == "The note is empty.\n" + NOT_SENT
    assert result.completion == Completion.NO_WRITE and result.ok


@pytest.mark.parametrize("how", ["ok", "silent", "rejects", "ack_lost", "partial"])
def test_the_answer_about_a_write_is_the_same_in_both_modes(how):
    answers = {mode: App(use(put()), say("It is all saved."), mode=mode, store=Store(put=how)).run().text
               for mode in ("enforce", "report")}
    assert answers["report"] == answers["enforce"] and "It is all saved." not in answers["report"]


def test_report_mode_does_not_quote_what_was_read():
    app = App(plan(step_tool("s1", "get"), step_tool("s2", "put", after=("s1",))), use(call("get", key="a")), "read it",
              "nothing to change", DONE, planned=True, mode="report")
    app.store.data["a"] = "private words"
    result = app.run()
    assert app.store.gets == ["a"] and result.completion == Completion.FAILED
    assert "private words" not in result.text and NOT_SENT in result.text
