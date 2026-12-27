"""The holder of a request id (docs/STEP1_WRITE_TRUTH_DESIGN.md, "Who a request id belongs to"). The id is the tenant's;
the user who first wrote under it holds it. Only the holder is asked to approve a write under it or sends one, nobody is asked
twice about a write that is on its way or done, and another user of the tenant is told that something is open and nothing of
what it is.

Every expected value here is written by hand. Offline: the scripted model and a fake store.
"""
import dataclasses
import threading

import pytest
from test_tenant_identity import (KINDS, LONG, MAY, NORTH, NORTH_TOO, SOUTH, TASK, UNSETTLED, Overtaken, Site, Who, inner,
                                  release, why_not)
from test_write_truth import DONE, Store, plan

from hermes_agent import Completion as C
from hermes_agent import MemoryJournal, Verdict, WriteState
from hermes_agent.journal import JournalError, RequestConflict, owner_hash
from hermes_agent.testing import ScriptedModel, say, step_fixed
from hermes_store import FileJournal
from secbase.core import events

S = WriteState
ME, OTHER = NORTH, NORTH_TOO
CHANGED = {"permissions": MAY, "session_id": "s9", "tenant_id": "north", "role": "admin", "id": "u1"}
LIMITED = Who(tenant_id="north", permissions=MAY - {"write"})           # the same user, who may not write

NOTHING = ["not_repeated"]
CONFLICT, OPEN_, DONE_BEFORE, SENT = ["request_conflict"], ["reconciliation_required"], ["already_done"], [""]

# what the first run left -> (the same write again, another write, nothing), each (completion, words, sends, asked)
HOLDER = {
    "verified": ((C.COMPLETED, DONE_BEFORE, 0, 0), (C.FAILED, CONFLICT, 0, 0), (C.NO_WRITE, [], 0, 0)),
    "failed": ((C.FAILED, NOTHING, 0, 0), (C.FAILED, CONFLICT, 0, 0), (C.FAILED, [], 0, 0)),
    "unknown": ((C.UNKNOWN, OPEN_, 0, 0), (C.UNKNOWN, CONFLICT, 0, 0), (C.UNKNOWN, [], 0, 0)),
    "unconfirmed": ((C.UNKNOWN, OPEN_, 0, 0), (C.UNKNOWN, CONFLICT, 0, 0), (C.UNCONFIRMED, [], 0, 0)),
    "partial": ((C.UNKNOWN, OPEN_, 0, 0), (C.UNKNOWN, CONFLICT, 0, 0), (C.PARTIAL, [], 0, 0)),
    "never_sent": ((C.COMPLETED, SENT, 1, 1), (C.FAILED, CONFLICT, 0, 0), (C.FAILED, [], 0, 0)),
}
STRANGER = {
    "verified": ((C.COMPLETED, DONE_BEFORE, 0, 0), (C.FAILED, CONFLICT, 0, 0), (C.NO_WRITE, [], 0, 0)),
    "failed": ((C.FAILED, NOTHING, 0, 0), (C.FAILED, CONFLICT, 0, 0), (C.FAILED, [], 0, 0)),
    "unknown": ((C.UNKNOWN, OPEN_, 0, 0), (C.UNKNOWN, CONFLICT, 0, 0), (C.UNKNOWN, [], 0, 0)),
    "unconfirmed": ((C.UNKNOWN, OPEN_, 0, 0), (C.UNKNOWN, CONFLICT, 0, 0), (C.UNKNOWN, [], 0, 0)),
    "partial": ((C.UNKNOWN, OPEN_, 0, 0), (C.UNKNOWN, CONFLICT, 0, 0), (C.UNKNOWN, [], 0, 0)),
    "never_sent": ((C.FAILED, CONFLICT, 0, 0), (C.FAILED, CONFLICT, 0, 0), (C.FAILED, [], 0, 0)),
}
FIRST = {"verified": {}, "failed": {"put": "rejects"}, "partial": {"put": "partial"}, "never_sent": {}, **UNSETTLED}
CALLERS = {"holder": (ME, HOLDER), "holder, new session and role": (CHANGED, HOLDER), "another user": (OTHER, STRANGER)}


def after(kind, state, **setup):
    """A request whose first run, by `ME`, left its write in `state`."""
    site = Site(kind, store=Store(**FIRST[state]), **setup)
    if state != "never_sent":
        site.run(ME)
    elif kind == "planned":
        site.run(ME, approve=False)
    else:
        site.run(LIMITED)
    if state == "never_sent":
        assert site.store.puts == [] and [r["current_state"] for r in site.journal.snapshot()] == [S.REFUSED]
    site.store.how_put, site.store.how_get = "ok", "ok"
    return site


def ask(site, who, what, approve=True):
    """One more run of the request: (its result, how much it sent, how often it asked)."""
    sent = len(site.store.puts)
    agent = site.agent(key="b" if what == "diff" else "a", approve=approve)
    if what == "none":
        replies = [say(plan(step_fixed("s1", "get", key="a"))), say(DONE)] if site.kind == "planned" else [say(DONE)]
        agent.model = ScriptedModel(replies)
    out = agent.run(who, TASK, request_id="req-1")
    return out, len(site.store.puts) - sent, len(site.approver.seen)


def words(out):
    return [e.error_class for e in inner(out).verification.entries]


def told(out):
    return [n for n in inner(out).verification.notices if n.subject == "call"]


# ------------------------------------------------------------------------------------------------ every state, every caller
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("state", HOLDER)
@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("what", ["same", "diff", "none"])
def test_what_a_later_run_of_a_request_comes_to(kind, state, caller, what):
    who, table = CALLERS[caller]
    completion, expected, sends, asked = table[state][("same", "diff", "none").index(what)]
    out, sent, times = ask(after(kind, state), who, what)
    assert (out.completion, words(out), sent, times) == (completion, expected, sends, asked if kind == "planned" else 0)
    assert out.ok == (completion in (C.COMPLETED, C.NO_WRITE))
    if caller == "another user" and what != "same":                            # they never asked for it: nothing of it shows
        assert "note a" not in out.text and not any("note a" in n.text for n in told(out))
        assert not any(e.target == "note a" for e in inner(out).verification.entries)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("state", HOLDER)
def test_nothing_another_user_does_changes_what_the_holder_is_told(kind, state):
    alone, visited = after(kind, state), after(kind, state)
    for what in ("same", "diff", "none"):
        ask(visited, OTHER, what)
    one, two = (ask(site, ME, "none")[0] for site in (alone, visited))
    if state in ("unknown", "unconfirmed", "partial"):   # as before: who asks for an open write again leaves it for a person
        assert two.completion == C.UNKNOWN and "note a" in two.text
    else:
        assert (one.completion, one.text) == (two.completion, two.text)


@pytest.mark.parametrize("what", ["same", "diff", "none"])
def test_after_another_users_run_the_holder_is_still_the_one_asked(what):
    site = after("planned", "never_sent")
    ask(site, OTHER, what)
    out, sent, asked = ask(site, ME, "same")
    assert (out.completion, words(out), sent, asked) == (C.COMPLETED, SENT, 1, 1)


def test_a_write_already_done_is_not_reported_as_refused_by_a_retrys_approver():
    site = after("planned", "verified")
    out, sent, asked = ask(site, ME, "same", approve=False)
    assert (out.completion, sent, asked) == (C.COMPLETED, 0, 0) and "Not carried out" not in out.text


def test_a_write_already_sent_in_this_run_is_not_put_to_the_approver_again():
    site = Site()
    agent = site.agent()
    both = plan(*(step_fixed(name, "put", key="a", text="hello") for name in ("s1", "s2")))
    agent.model = ScriptedModel([say(both), say(DONE)])
    out = agent.run(ME, TASK, request_id="req-1")
    assert (len(site.approver.seen), len(site.store.puts), out.completion) == (1, 1, C.PARTIAL)     # s2 is refused, as before
    assert words(out) == ["", "already_done"]


@pytest.mark.parametrize("who", [LIMITED, dataclasses.replace(LIMITED, id="u2")], ids=["holder", "another user"])
def test_a_caller_who_may_not_write_sends_nothing(who):
    out, sent, asked = ask(after("planned", "never_sent"), who, "same")
    assert (out.completion, sent, asked) == (C.FAILED, 0, 0)


@pytest.mark.parametrize("kind", KINDS)
def test_holder_and_another_user_are_told_apart_past_64_characters(kind):
    first, second = (Who(id=LONG + tail, tenant_id="north") for tail in ("-anna", "-ben"))
    site = Site(kind, store=Store(**UNSETTLED["unknown"]))
    site.run(first)
    mine, theirs = ask(site, first, "none")[0], ask(site, second, "none")[0]
    assert mine.completion == C.UNKNOWN and "note a" in mine.text
    assert theirs.completion == C.UNKNOWN and "note a" not in theirs.text


# ------------------------------------------------------------------------------------------------ what another user is shown
OPEN_LINE = {"en": "Needs checking: an earlier action under this request id is not settled.",
             "hinglish": "Jaanch zaroori hai: is request id par pehle ka ek action abhi tay nahi hua hai.",
             "hi": "जाँच ज़रूरी है: इस request id पर पहले का एक काम अभी तय नहीं हुआ है।"}
REFUSED_LINE = {"en": "Not carried out: this request id can not be used by this caller.",
                "hinglish": "Nahi kiya gaya: yeh request id is caller ke liye istemal nahi ho sakta.",
                "hi": "नहीं किया गया: यह request id इस caller के लिए इस्तेमाल नहीं हो सकती।"}


class Speaking(Site):
    language, heard = "en", None

    def policy(self):
        heard = self.heard if self.heard is not None else []
        return dataclasses.replace(super().policy(), language=self.language,
                                   on_escalate=lambda principal, escalation: heard.append(escalation.writes))


@pytest.mark.parametrize("language", ["en", "hinglish", "hi"])
@pytest.mark.parametrize("state,lines,outcome", [("unknown", OPEN_LINE, "reconciliation_required"),
                                                 ("never_sent", REFUSED_LINE, "refused")], ids=["open", "not done"])
def test_what_another_user_is_shown_names_nothing(language, state, lines, outcome):
    site = Speaking(store=Store(**FIRST[state]))
    site.language, site.heard = language, []
    site.run(ME, approve=state != "never_sent")
    site.heard.clear()
    site.store.how_put, site.store.how_get = "ok", "ok"
    seen = len(site.sink.events)
    out, _sent, _asked = ask(site, OTHER, "none")
    assert not [e for e in site.sink.events[seen:] if e.type == events.INTERNAL_ERROR]
    logged = repr([(e.type, e.detail) for e in site.sink.events])
    assert "note a" not in logged and "handler_failed" not in repr(told(out))
    notice, = told(out)
    assert (notice.n, notice.tool, notice.outcome, notice.text) == (0, "", outcome, lines[language])
    assert lines[language] in out.text and "note a" not in out.text and "put" not in out.text
    assert inner(out).verification.entries == ()
    if state == "unknown":
        assert site.heard == [((0, "", "reconciliation_required"),)]


def test_the_view_another_user_is_given_carries_nothing_of_the_holders_entry():
    journal = MemoryJournal()
    for run_id, user in (("first", "u1"), ("visit", "u2")):
        journal.open_run(run_id, principal_id=user, request_key="r", owner_key=owner_hash(user))
    entry = journal.request(intent_key="k", run_id="first", principal_id="u1", tool_name="put", operation="update",
                            target="note a", call_n=3, request_key="r", payload_key="p", owner_key=owner_hash("u1"))
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, S.UNKNOWN_WRITE, error_class="handler_failed", receipt="ref-77",
                   evidence=(("receipt", "abc"),))
    before = journal.snapshot()
    view, = journal.carried("visit", "r")
    shown = {name: value for name, value in dataclasses.asdict(view).items() if value not in ("", (), None, 0, 0.0, False)}
    assert shown == {"current_state": S.RECONCILIATION_REQUIRED, "approval_state": "not_asked",
                     "error_class": "reconciliation_required"}
    assert journal.snapshot() == before


# ------------------------------------------------------------------------------------------------ the journal's own guard
def reserved(journal, run_id, user, payload="p", intent="k"):
    journal.open_run(run_id, principal_id=user, request_key="r", owner_key=owner_hash(user))
    return journal.reserve(intent_key=intent, run_id=run_id, principal_id=user, tool_name="put", operation="update",
                           target="note a", request_key="r", payload_key=payload, owner_key=owner_hash(user))


@pytest.mark.parametrize("user,word", [("u1", "reconciliation_required"), ("u2", "reconciliation_required")])
def test_a_write_another_run_is_about_to_send_is_put_to_nobody_and_can_not_be_sent(user, word):
    journal = MemoryJournal()
    first = reserved(journal, "first", "u1")
    second = reserved(journal, "second", user)
    assert (first.approval_state, second.approval_state, second.error_class) == ("pending_approval", "not_asked", word)
    journal.settle(first.action_id, S.REFUSED, error_class="denied", approval_state="denied")
    with pytest.raises((JournalError, RequestConflict)):                        # nobody said yes to this entry
        journal.dispatch(second.action_id, approval_state="approved")


def test_only_the_holder_is_asked_and_sends():
    journal = MemoryJournal()
    first = reserved(journal, "first", "u1")
    journal.settle(first.action_id, S.REFUSED, error_class="denied", approval_state="denied")
    theirs = reserved(journal, "visit", "u2")
    assert (theirs.approval_state, theirs.error_class) == ("not_asked", "request_conflict")
    journal.open_run("plain", principal_id="u2", request_key="r", owner_key=owner_hash("u2"))
    unasked = journal.request(intent_key="k2", run_id="plain", principal_id="u2", tool_name="put", operation="update",
                              target="note a", request_key="r", payload_key="p", owner_key=owner_hash("u2"))
    with pytest.raises(RequestConflict):
        journal.dispatch(unasked.action_id)
    again = reserved(journal, "again", "u1")
    assert (again.approval_state, journal.dispatch(again.action_id, approval_state="approved").current_state) == (
        "pending_approval", S.DISPATCHED)


def test_a_write_left_open_by_another_request_is_still_reported_by_this_one():
    site = Site(store=Store(**UNSETTLED["unknown"]))
    site.agent().run(ME, TASK)                                                  # no request id
    site.store.how_put = "ok"                                                   # and it still can not be read back
    out, sent, _asked = ask(site, ME, "same")
    assert (words(out), sent, out.completion) == (OPEN_, 0, C.UNKNOWN)
    later, _sent, _asked = ask(site, ME, "none")
    assert later.completion == C.UNKNOWN


# ------------------------------------------------------------------------------------------------ denied, cancelled, crashed
def test_a_cancelled_write_is_asked_about_again_and_only_its_holder_is():
    site, gave_up = Site(), []
    agent = site.agent()
    agent.approver = lambda *_: gave_up.append(True) or True
    agent.run(ME, TASK, request_id="req-1", cancel=lambda: bool(gave_up))
    assert site.store.puts == []
    out, sent, asked = ask(site, OTHER, "same")
    assert (out.completion, words(out), sent, asked) == (C.FAILED, CONFLICT, 0, 0)
    out, sent, asked = ask(site, ME, "same")
    assert (out.completion, sent, asked) == (C.COMPLETED, 1, 1)


class Died(BaseException):
    """The process ends: nothing after this runs."""


@pytest.mark.parametrize("who,expected", [(ME, (C.COMPLETED, 1, 1)), (OTHER, (C.FAILED, 0, 0))],
                         ids=["holder", "another user"])
def test_after_a_crash_while_the_approval_was_open_only_the_holder_is_asked(tmp_path, who, expected):
    file, store = tmp_path / "journal.json", Store()

    def die(*_):
        raise Died

    with pytest.raises(Died), FileJournal(file) as journal:
        agent = Site(journal=journal, store=store).agent()
        agent.approver = die
        agent.run(ME, TASK, request_id="req-1")
    with FileJournal(file) as journal:
        out, sent, asked = ask(Site(journal=journal, store=store), who, "same")
    assert (out.completion, sent, asked) == expected


@pytest.mark.parametrize("who", [ME, OTHER], ids=["holder", "another user"])
def test_after_a_crash_while_sending_nobody_is_asked_and_nothing_is_sent(tmp_path, who):
    class Dying(Store):
        def put(self, key, text):
            self.puts.append((key, text))
            raise Died

    file, store = tmp_path / "journal.json", Dying()
    with pytest.raises(Died), FileJournal(file) as journal:
        Site(journal=journal, store=store).run(ME)
    with FileJournal(file) as journal:
        out, sent, asked = ask(Site(journal=journal, store=store), who, "same")
    assert (out.completion, words(out), sent, asked) == (C.UNKNOWN, OPEN_, 0, 0)


# ------------------------------------------------------------------------------------------------ at the same time
class Waiting:
    """An approver that does not answer until it is told to."""

    def __init__(self, answer):
        self.answer, self.seen, self.inside, self.go = answer, [], threading.Event(), threading.Event()

    def __call__(self, principal, request):
        self.seen.append(request)
        self.inside.set()
        assert self.go.wait(30)
        return self.answer


def while_the_approval_is_open(answer, who, what="same"):
    """(the site, the result of the run made while the holder's approval was open). The holder's run has ended."""
    site, waiting = Site(), Waiting(answer)
    agent = site.agent()
    agent.approver = waiting
    first = threading.Thread(target=lambda: agent.run(ME, TASK, request_id="req-1"))
    first.start()
    try:
        assert waiting.inside.wait(30)
        second = Site(journal=site.journal, store=site.store)
        out, sent, asked = ask(second, who, what)
        assert (sent, asked, site.store.puts) == (0, 0, [])
    finally:
        waiting.go.set()
        first.join(30)
    assert len(waiting.seen) == 1 and len(site.store.puts) == (1 if answer else 0)
    return site, out


@pytest.mark.parametrize("answer", [True, False], ids=["approved", "denied"])
@pytest.mark.parametrize("who", [ME, CHANGED, OTHER], ids=["holder", "holder, new session", "another user"])
def test_a_run_made_while_the_approval_is_open_asks_nobody_and_is_unknown(who, answer):
    site, out = while_the_approval_is_open(answer, who)
    assert out.completion == C.UNKNOWN and not out.ok
    assert "reconciliation_required" in [n.outcome for n in told(out)]
    later = ask(site, ME, "none")[0]                                     # what it left does not outlast the answer
    assert later.completion == (C.NO_WRITE if answer else C.FAILED)


@pytest.mark.parametrize("answer", [True, False], ids=["approved", "denied"])
@pytest.mark.parametrize("kind", ["plain", "tree"])
def test_a_run_that_needs_no_approval_sends_nothing_while_the_write_is_being_approved(kind, answer):
    site, waiting = Site(), Waiting(answer)
    agent = site.agent()
    agent.approver = waiting
    first = threading.Thread(target=lambda: agent.run(ME, TASK, request_id="req-1"))
    first.start()
    try:
        assert waiting.inside.wait(30)
        second = Site(kind, journal=site.journal, store=site.store).run(ME)
        assert site.store.puts == [] and second.completion == C.UNKNOWN and not second.ok
    finally:
        waiting.go.set()
        first.join(30)
    assert len(site.store.puts) == (1 if answer else 0)             # a no that is given afterwards is still a no


@pytest.mark.parametrize("kind", ["plain", "tree"])
def test_nor_once_it_is_approved_and_about_to_go(kind):
    site, done = Site(journal=Overtaken()), []
    second = Site(kind, journal=site.journal, store=site.store)
    site.journal.other = lambda: done.append((second.run(ME), list(site.store.puts)))
    first = site.run(ME)
    (other, sent_by_then), = done
    assert sent_by_then == [] and len(site.store.puts) == 1
    assert other.completion == C.UNKNOWN and first.completion == C.COMPLETED


@pytest.mark.parametrize("who", [ME, OTHER], ids=["holder", "another user"])
def test_a_run_made_during_the_wait_does_not_stop_the_next_approval_or_the_release(who):
    site, _out = while_the_approval_is_open(False, who)
    assert release(site, ME).generation == 0
    site, _out = while_the_approval_is_open(False, who)
    out, sent, asked = ask(site, ME, "same")
    assert (out.completion, sent, asked) == (C.COMPLETED, 1, 1)


def test_another_user_releases_nothing():
    site, _out = while_the_approval_is_open(False, OTHER)
    assert why_not(release, site, OTHER, OTHER) == "not_authorized"


@pytest.mark.parametrize("kind", ["plain", "tree"])
def test_another_user_can_not_send_the_holders_write_while_it_is_about_to_go(kind):
    site, done = Site(kind, journal=Overtaken()), []
    second = Site(kind, journal=site.journal, store=site.store)
    site.journal.other = lambda: done.append(second.run(OTHER))
    first = site.run(ME)
    assert first.completion == C.COMPLETED and len(site.store.puts) == 1
    assert done[0].completion == C.UNKNOWN and not done[0].ok


@pytest.mark.parametrize("how,word,completion", [(UNSETTLED["unknown"], "reconciliation_required", C.UNKNOWN),
                                                 ({}, "already_done", C.COMPLETED),
                                                 ({"put": "rejects"}, "not_repeated", C.FAILED)],
                         ids=["unknown", "verified", "failed"])
@pytest.mark.parametrize("kind", ["plain", "tree"])
def test_another_user_overtaken_by_the_holders_send_is_told_what_became_of_it(kind, how, word, completion):
    site = after(kind, "never_sent", journal=Overtaken())      # the holder's entry is on record, nothing is sent
    site.store.how_put, site.store.how_get = how.get("put", "ok"), how.get("get", "ok")
    theirs = Site(kind, journal=site.journal, store=site.store)
    site.journal.other = lambda: site.run(ME)                   # the holder sends, after the other user's last look
    out = theirs.run(OTHER)
    assert (out.completion, words(out), len(site.store.puts)) == (completion, [word], 1)


class CheckFailsOnce(Site):
    """The check passes, except the second time it is made: as the first step is about to go."""
    made = 0

    def policy(self):
        base = super().policy()

        def check(*_):
            self.made += 1
            return Verdict.FAILED if self.made == 2 else Verdict.PASSED

        return dataclasses.replace(base, contracts={"put": dataclasses.replace(base.contracts["put"], precheck=check)})


def test_a_write_approved_and_then_not_run_is_on_record_as_approved():
    site = CheckFailsOnce()
    agent = site.agent()
    agent.limits = dataclasses.replace(agent.limits, max_repeat=1)      # the second step is one call too many
    agent.model = ScriptedModel([say(plan(step_fixed("s1", "put", key="a", text="hello"),
                                          step_fixed("s2", "put", key="a", text="hello"))), say(DONE)])
    agent.run(ME, TASK, request_id="req-1")
    rows = [(r["current_state"], r["approval_state"]) for r in site.journal.snapshot()]
    assert (rows, len(site.approver.seen), site.store.puts) == ([(S.REFUSED, "approved")] * 2, 2, [])


class Lost(MemoryJournal):
    """Another run comes in as this one is about to send, and this one's send can not be recorded."""
    other = None

    def dispatch(self, action_id, **kwargs):
        other, self.other = self.other, None
        if other:
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(30)
            raise OSError("disk")
        return super().dispatch(action_id, **kwargs)


@pytest.mark.parametrize("who", [ME, OTHER], ids=["holder", "another user"])
def test_a_run_made_as_the_holder_was_about_to_send_does_not_keep_the_id(who):
    site = Site("plain", journal=Lost())
    second = Site("plain", journal=site.journal, store=site.store)
    site.journal.other = lambda: second.run(who)
    site.run(ME)
    assert len(site.store.puts) == (1 if who == ME else 0)          # the holder's own second run sends; another user's can not
    if who == OTHER:
        assert ask(site, ME, "none")[0].completion == C.FAILED
        assert release(site, ME).generation == 0


@pytest.mark.parametrize("kind", ["plain", "planned"])
def test_two_users_racing_for_a_new_id_ask_once_and_send_once(kind):
    for _ in range(20):
        journal, store, start, asked, outs = MemoryJournal(), Store(), threading.Barrier(8), [], []

        def go(who):
            agent = Site(kind, journal=journal, store=store).agent()
            if kind == "planned":
                agent.approver = lambda principal, request: asked.append(principal.id) or True
            start.wait(30)
            outs.append((who.id, agent.run(who, TASK, request_id="req-1")))

        threads = [threading.Thread(target=go, args=(who,)) for who in (ME, OTHER) * 4]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        rows = journal.snapshot()
        holder = rows[0]["owner_key"]
        assert len(outs) == 8 and len(store.puts) == 1
        assert {r["owner_key"] for r in rows if r["dispatched_at"] is not None} == {holder}
        assert [owner_hash(who) for who in asked] == ([holder] if kind == "planned" else [])
        assert all(out.completion in (C.UNKNOWN, C.FAILED, C.COMPLETED) for _who, out in outs)


def test_one_users_runs_at_once_are_asked_once():
    for _ in range(20):
        journal, store, start, asked, outs = MemoryJournal(), Store(), threading.Barrier(8), [], []

        def go():
            agent = Site(journal=journal, store=store).agent()
            agent.approver = lambda principal, request: asked.append(True) or True
            start.wait(30)
            outs.append(agent.run(ME, TASK, request_id="req-1"))

        threads = [threading.Thread(target=go) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert (len(asked), len(store.puts), len(outs)) == (1, 1, 8)
        assert {(o.completion, o.ok) for o in outs} <= {(C.COMPLETED, True), (C.UNKNOWN, False)}


# ------------------------------------------------------------------------------------------------ whatever else happens
def test_after_the_id_is_released_whoever_writes_next_holds_it():
    site = after("planned", "never_sent")
    release(site, ME)
    out, sent, asked = ask(site, OTHER, "same")
    assert (out.completion, sent, asked) == (C.COMPLETED, 1, 1)
    out, sent, asked = ask(site, ME, "same")
    assert (out.completion, words(out), sent, asked) == (C.COMPLETED, DONE_BEFORE, 0, 0)


def test_a_cancel_while_a_retry_looks_on_leaves_the_write_for_its_holder():
    site, waiting = Site(), Waiting(True)
    agent = site.agent()
    agent.approver = waiting
    first = threading.Thread(target=lambda: agent.run(ME, TASK, request_id="req-1", cancel=waiting.go.is_set))
    first.start()
    try:
        assert waiting.inside.wait(30)
        out, sent, asked = ask(Site(journal=site.journal, store=site.store), ME, "same")
        assert (out.completion, sent, asked) == (C.UNKNOWN, 0, 0)
    finally:
        waiting.go.set()
        first.join(30)
    assert site.store.puts == []
    out, sent, asked = ask(site, ME, "same")
    assert (out.completion, sent, asked) == (C.COMPLETED, 1, 1)


class Careless(MemoryJournal):
    """A journal that puts a write to nobody and would then let it be sent."""

    def reserve(self, **entry):
        return self.request(**entry, approval_state="not_asked")

    def dispatch(self, action_id, **kwargs):
        self._put(dataclasses.replace(self.get(action_id), approval_state="pending_approval"))
        return super().dispatch(action_id, **kwargs)


def test_a_write_put_to_nobody_is_not_sent_even_by_a_journal_that_would_let_it():
    site = Site(journal=Careless())
    out = site.run(ME)
    assert (site.store.puts, site.approver.seen) == ([], [])
    assert out.completion == C.UNKNOWN and not out.ok


# ------------------------------------------------------------------------------------------------ what counts as on its way
THIRD = dataclasses.replace(NORTH, id="u3")


def test_a_write_turned_down_is_asked_about_again_while_its_run_still_goes_on():
    site, seen = Site(), {}
    agent = site.agent()
    agent.model = ScriptedModel([say(plan(step_fixed("s1", "put", key="a", text="hello"),
                                          step_fixed("s2", "put", key="b", text="hello"))), say(DONE)])

    def approve(principal, request):
        if request.step_number == 1:
            return False
        seen["ask"] = ask(Site(journal=site.journal, store=site.store), ME, "same")       # the first run is still going
        return False

    agent.approver = approve
    agent.run(ME, TASK, request_id="req-1")
    out, sent, asked = seen["ask"]
    assert (out.completion, sent, asked, words(out)) == (C.UNKNOWN, 1, 1, SENT)           # unknown: "b" is being approved


def test_an_entry_put_to_nobody_holds_nothing_back():
    journal = MemoryJournal()
    first = reserved(journal, "first", "u1")
    assert reserved(journal, "second", "u1").approval_state == "not_asked"               # and left as it is, its run open
    journal.settle(first.action_id, S.REFUSED, error_class="denied", approval_state="denied")
    assert reserved(journal, "third", "u1").approval_state == "pending_approval"


def test_an_entry_for_another_write_is_not_taken_for_one_on_its_way():
    journal = MemoryJournal()
    first = reserved(journal, "first", "u1")
    journal.dispatch(first.action_id, approval_state="approved")
    journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED)
    journal.settle(first.action_id, S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))
    journal.open_run("other", principal_id="u1", request_key="r", owner_key=owner_hash("u1"))
    journal.request(intent_key="k2", run_id="other", principal_id="u1", tool_name="put", operation="update",
                    target="note b", request_key="r", payload_key="q", owner_key=owner_hash("u1"))       # not yet refused
    journal.open_run("visit", principal_id="u2", request_key="r", owner_key=owner_hash("u2"))
    assert [e.error_class for e in journal.carried("visit", "r")] == ["request_conflict"]


@pytest.mark.parametrize("answer,expected", [(True, C.NO_WRITE), (False, C.FAILED)], ids=["approved", "denied"])
def test_what_a_turned_away_run_left_does_not_open_the_request_for_another_user(answer, expected):
    site, _out = while_the_approval_is_open(answer, ME)
    assert ask(site, OTHER, "none")[0].completion == expected


def test_what_one_other_user_tried_is_nothing_to_a_third():
    site = after("planned", "verified")
    ask(site, OTHER, "diff")
    assert ask(site, THIRD, "none")[0].completion == C.NO_WRITE


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("state", ["failed", "never_sent"])
def test_a_user_refused_for_what_they_asked_is_told_that_once(kind, state):
    out, _sent, _asked = ask(after(kind, state), OTHER, "diff")
    assert len(told(out)) == 1


class Refusing(Careless):
    def reserve(self, **entry):
        return self.request(**entry, approval_state="not_asked", error_class="request_conflict")


def test_the_word_the_journal_gives_is_what_the_write_is_refused_with():
    site = Site(journal=Refusing())
    out = site.run(ME)
    row, = site.journal.snapshot()
    assert (words(out), row["dispatched_at"], site.approver.seen, site.store.puts) == (CONFLICT, None, [], [])


# ------------------------------------------------------------------------------------------------ the intent hash
def test_the_intent_hash_says_nothing_of_who_asks_or_under_which_request():
    site = Site()
    for who, request_id in ((ME, "req-1"), (OTHER, "req-2"), (SOUTH, "req-3"), (CHANGED, "req-4")):
        site.run(who, request_id=request_id)
    site.run(ME, request_id="req-5", text="something else")
    keys = [row["payload_key"] for row in site.journal.snapshot()]
    assert len(keys) == 5 and len(set(keys[:4])) == 1 and keys[4] != keys[0]
