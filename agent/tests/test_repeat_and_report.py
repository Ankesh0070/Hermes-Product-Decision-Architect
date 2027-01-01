"""Four things around a write that is asked for again and around the journal's answer: the volume of a "not run again" reply,
the numbers of the replies when another run confirmed the write meanwhile, the answer when the described phrase can not be
sent, and an escalation callback that fails.

Offline: the scripted model and fake tools.
"""
import test_intent_identity
from test_write_truth import DONE, App, Store, put

from hermes_agent import Completion, Limits, MemoryJournal, Stop
from hermes_agent.testing import call, use
from secbase.core import events, outputguard


def asked_again(**limits):
    """A second run of one request. The first run did its write, so the second one does not send it."""
    store, journal = Store(), MemoryJournal()
    test_intent_identity.App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    app = test_intent_identity.App(use(put()), DONE, store=store, journal=journal, limits=Limits(max_steps=30, **limits))
    result = app.run(request_id="req-1")
    assert len(store.puts) == 1
    return app, result


def test_the_reply_for_a_write_that_is_not_run_again_counts_toward_the_volume():
    _app, free = asked_again()
    [reply] = [step for step in free.trace if step.outcome == "reused"]
    app, bounded = asked_again(max_chars=reply.chars)          # room for that reply alone, and the call already took some
    assert (bounded.stop, bounded.detail) == (Stop.BUDGET, "chars")
    assert len(app.model.seen) == 1


class ConfirmedMeanwhile(MemoryJournal):
    """Another run sends the same write and confirms it, after this run has looked and before it sends."""

    def __init__(self, store):
        super().__init__()
        self.store, self.raced = store, False

    def dispatch(self, action_id, **kwargs):
        if not self.raced:
            self.raced = True
            App(use(put()), DONE, store=self.store, journal=self).run()
        return super().dispatch(action_id, **kwargs)


def replies_when_another_run_was_first():
    """The ids of the tool replies the model is given: a read of "b", then the write of "a" that the other run made."""
    store = Store()
    app = App(use(call("get", key="b")), use(put()), DONE, store=store, journal=ConfirmedMeanwhile(store))
    app.run()
    assert len(store.puts) == 1                                # the other run sent it, this one did not
    return [message.call_id for message in app.model.seen[-1][1] if message.role == "tool"]


def test_no_two_replies_share_an_id_when_another_run_confirmed_the_write():
    ids = replies_when_another_run_was_first()
    assert len(ids) == 2 and len(set(ids)) == 2


def test_the_write_is_numbered_after_the_read_back_when_another_run_confirmed_it():
    assert replies_when_another_run_was_first() == ["call_1", "call_3"]          # call_2 is the read-back


def test_an_answer_the_guard_refuses_is_composed_again_without_the_described_phrase():
    app = App(use(put()), DONE)
    inspect, refused = app.agent.guard.inspect, []

    def refuse_the_phrase(text):
        if "note a" in text:                                   # what the tool's contract calls this write
            refused.append(text)
            raise outputguard.OutputWithheld(["test"], [])
        return inspect(text)

    app.agent.guard.inspect = refuse_the_phrase
    result = app.run()
    assert len(refused) == 1
    # compared through ascii(): on Windows mutation_check.py can not read a failure that prints the curly quotes as UTF-8
    assert ascii(result.text) == ascii("Done and confirmed: \u201cput\u201d.")          # the write by its tool's name
    assert result.completion == Completion.COMPLETED


def test_an_escalation_callback_that_raises_does_not_take_the_result_away():
    told = []

    def pager_down(principal, escalation):
        told.append(escalation.writes)
        raise RuntimeError("pager down")

    app = App(use(put()), DONE, store=Store(put="lost_before"), on_escalate=pager_down)
    result = app.run()
    assert result.completion == Completion.UNKNOWN and len(told) == 1
    failed = [e for e in app.sink.of_type(events.INTERNAL_ERROR) if e.detail["stage"] == "agent_escalate"]
    assert len(failed) == 1
