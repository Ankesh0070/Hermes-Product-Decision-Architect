"""Who a request id belongs to (docs/STEP1_WRITE_TRUTH_DESIGN.md, "Who a request id belongs to"). The id is held under the
tenant, not under the user. The same id from another tenant is turned down, a caller whose tenant can not be told is turned
down, and nothing stands in for the configured tenant: not another field and not the caller's id.

Offline: the scripted model and a fake store.
"""
import dataclasses
import hashlib
import json
import threading
from dataclasses import dataclass

import pytest
from test_caller_identity import guard_for
from test_write_truth import DONE, READ_BACK, Store, classify, plan

from hermes_agent import (Agent, Completion, ExecutionPolicy, MemoryJournal, Orchestrator, PlanPolicy, PlannedAgent,
                          RecursionPolicy, ReleaseRefused, Stop, ToolContract, VerificationPolicy, WritePolicy, WriteState)
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, say, step_fixed, use
from hermes_store import FileJournal
from hermes_store.file_journal import JournalCorrupt, _canonical
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

S = WriteState
TASK = "Do the task and report."
CONFLICT, REQUIRED = "tenant_identity_conflict", "tenant_identity_required"
MAY = frozenset({"read", "write", "release", "agent.delegate"})
KINDS = ("plain", "planned", "tree")
UNSETTLED = {"unknown": dict(put="ack_lost", get="crash"), "unconfirmed": dict(put="ok", get="crash")}
OUTCOMES = {"verified": dict(), **UNSETTLED}


@dataclass(frozen=True)
class Who:
    id: str = "u1"
    tenant_id: object = None
    org_id: object = None
    workspace_id: object = None
    role: str = "member"
    session_id: str = "s1"
    permissions: frozenset = MAY


NORTH, SOUTH, NOBODY = Who(tenant_id="north"), Who(tenant_id="south"), Who()
NORTH_TOO = Who(id="u2", tenant_id="north")                                   # another user of the same tenant
OPERATOR = Who(id="ops", tenant_id="north", permissions=frozenset({"operate"}))


def may(principal, permission):
    held = principal["permissions"] if isinstance(principal, dict) else principal.permissions
    return permission in held


class Site:
    """One application: one store, one journal, one security log. Every `run` is a new agent on them. `key` is the tenant
    field it configures, `single` the tenant of an application that declares it has only one."""

    def __init__(self, kind="planned", *, journal=None, store=None, key="tenant_id", single=""):
        self.kind, self.key, self.single = kind, key, single
        self.store = store or Store()
        self.journal = MemoryJournal() if journal is None else journal
        self.sink = events.MemorySink()
        self.log = events.SecurityLog(self.sink)
        self.model = self.approver = None

    def policy(self):
        declared = {**({"tenant_key": self.key} if self.key else {}), **({"single_tenant": self.single} if self.single else {})}
        write = WritePolicy(classify, operation="update", rejects_cleanly=True)
        return VerificationPolicy(mode="enforce", require_claims=True, journal=self.journal, release_permission="release",
                                  operator_permission="operate", **declared,
                                  contracts={"put": ToolContract(probe=READ_BACK, describe=lambda a: "note " + a["key"],
                                                                 write=write)})

    def runner(self):
        registry, key = ToolRegistry(), {"key": Param("str", max_len=40)}
        registry.register(Tool("get", "read", key, self.store.get))
        registry.register(Tool("put", "write", {**key, "text": Param("str", max_len=200)}, self.store.put))
        return ToolRunner(registry, authorize=may, log=self.log)

    def agent(self, key="a", text="hello", approve=True):
        runner = self.runner()
        options = dict(log=self.log, verification=self.policy(), execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))
        self.approver = ScriptedApprover(approve)
        if self.kind == "planned":
            self.model = ScriptedModel([say(plan(step_fixed("s1", "put", key=key, text=text))), say(DONE)])
            return PlannedAgent(self.model, runner, approver=self.approver, **options)
        self.model = ScriptedModel([use(call("put", key=key, text=text)), say(DONE)])
        if self.kind == "plain":
            return Agent(self.model, runner, **options)
        return Orchestrator(self.model, runner, policy=RecursionPolicy(child_tools=frozenset({"get"})),
                            plan_policy=PlanPolicy(auto_permissions=frozenset({"read", "write", "agent.delegate"})), **options)

    def run(self, who=NORTH, request_id="req-1", **what):
        return self.agent(**what).run(who, TASK, request_id=request_id)


def inner(out):
    return getattr(out, "result", out)


def states(out):
    return [(e.current_state, e.error_class) for e in inner(out).verification.entries]


def denials(site):
    return [e.detail.get("why") for e in site.sink.of_type(events.AUTHZ_DENIED)]


def turned_away(site, out, why, sends):
    """Refused before anything: no model call, nobody asked, nothing sent, nothing shown of anybody's record."""
    assert (out.stop, out.detail, out.completion, out.ok) == (Stop.REFUSED, why, Completion.FAILED, False)
    assert site.model.seen == [] and site.approver.seen == [] and len(site.store.puts) == sends
    assert inner(out).verification.entries == () and inner(out).verification.notices == ()
    assert "note a" not in out.text and "this request id can not be used by this caller" in out.text
    assert why in denials(site)


def why_not(function, *args, **kwargs):
    with pytest.raises(ReleaseRefused) as stop:
        function(*args, **kwargs)
    return stop.value.why


# ------------------------------------------------------------------------------------------------ 1. the tenant that holds it
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("how", sorted(UNSETTLED))
def test_the_same_tenant_does_not_send_an_unsettled_write_again(kind, how):
    site = Site(kind, store=Store(**UNSETTLED[how]))
    site.run()
    again = site.run()
    assert len(site.store.puts) == 1 and not again.ok and again.completion == Completion.UNKNOWN
    assert states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_tenant_is_told_a_verified_write_is_done(kind):
    site = Site(kind)
    site.run()
    again = site.run()
    assert len(site.store.puts) == 1 and again.ok and again.completion == Completion.COMPLETED
    assert states(again) == [(S.REFUSED, "already_done")]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("who", [NORTH, NORTH_TOO], ids=["same_user", "another_user"])
def test_a_changed_intent_under_the_same_id_is_a_conflict(kind, who):
    site = Site(kind)
    site.run()
    other = site.run(who, text="something else")
    assert site.store.puts == [("a", "hello")] and not other.ok and other.completion == Completion.FAILED
    assert "request_conflict" in [reason for _state, reason in states(other)]


def test_session_role_and_field_order_are_not_part_of_the_identity():
    site = Site()
    site.run()
    for later in (dataclasses.replace(NORTH, session_id="s9", role="admin"),
                  {"permissions": MAY, "session_id": "s9", "tenant_id": "north", "role": "admin", "id": "u1"},
                  {"id": "u1", "tenant_id": "north", "permissions": MAY}):
        again = site.run(later)
        assert again.ok and states(again) == [(S.REFUSED, "already_done")]
    assert len(site.store.puts) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_another_user_of_the_tenant_meets_the_same_reservation(kind):
    site = Site(kind, store=Store(**UNSETTLED["unknown"]))
    site.run()
    again = site.run(NORTH_TOO)
    assert len(site.store.puts) == 1 and again.completion == Completion.UNKNOWN
    assert states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]


@pytest.mark.parametrize("kind", KINDS)
def test_another_user_of_the_tenant_is_not_shown_what_the_first_wrote(kind):
    site = Site(kind)
    site.run()
    other = site.run(NORTH_TOO, key="b")
    assert site.store.puts == [("a", "hello")] and other.completion == Completion.FAILED
    assert "note a" not in other.text and {n.text for n in inner(other).verification.notices if "note a" in n.text} == set()
    assert [e.target for e in inner(other).verification.entries] == ["note b"]


# ------------------------------------------------------------------------------------------------ 2. another tenant
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("how", sorted(OUTCOMES))
def test_the_same_user_id_in_another_tenant_is_turned_down(kind, how):
    site = Site(kind, store=Store(**OUTCOMES[how]))
    site.run()
    before = site.journal.snapshot()
    turned_away(site, site.run(SOUTH), CONFLICT, sends=1)
    assert site.journal.snapshot() == before                    # nothing of the other tenant's attempt is written down


def test_another_tenants_attempt_holds_nothing_up():
    site = Site()
    site.run()
    site.run(SOUTH)
    again = site.run()
    assert again.ok and states(again) == [(S.REFUSED, "already_done")] and len(site.store.puts) == 1


def test_another_tenant_uses_another_id():
    site = Site()
    site.run()
    other = site.run(SOUTH, request_id="req-2")
    assert other.ok and len(site.store.puts) == 2


@pytest.mark.parametrize("kind", KINDS)
def test_two_workspaces_one_user(kind):
    site = Site(kind, key="workspace_id")
    one, two = Who(workspace_id="w1"), Who(workspace_id="w2")
    site.run(one)
    turned_away(site, site.run(two), CONFLICT, sends=1)


@pytest.mark.parametrize("named", [True, False], ids=["policy_names_the_key", "nobody_names_it"])
def test_two_workspaces_behind_a_wrapped_authorize(named):
    """The Guard's tenant key can not be seen through a wrapper: the policy names it, or no request id is taken."""
    store, sink, journal = Store(), events.MemorySink(), MemoryJournal()
    runner = guard_for("workspace_id", sink).tool_runner({"get": store.get, "put": store.put})
    real = runner.authorize
    runner.authorize = lambda principal, permission: real(principal, permission)

    def run(workspace):
        write = WritePolicy(classify, operation="update", rejects_cleanly=True)
        policy = VerificationPolicy(mode="enforce", require_claims=True, journal=journal,
                                    contracts={"put": ToolContract(probe=READ_BACK, write=write)},
                                    **({"tenant_key": "workspace_id"} if named else {}))
        model = ScriptedModel([say(plan(step_fixed("s1", "put", key="a", text="hello"))), say(DONE)])
        agent = PlannedAgent(model, runner, verification=policy, approver=ScriptedApprover(True),
                             execution=ExecutionPolicy(read_only_tools=frozenset({"get"})),
                             policy=PlanPolicy(auto_permissions=frozenset({"authenticated"})))
        who = {"id": "u1", "workspace_id": workspace, "roles": ["member"]}
        return agent.run(who, TASK, request_id="req-1")

    if not named:
        with pytest.raises(ValueError, match="tenant"):
            run("w1")
        assert store.puts == [] and journal.snapshot() == []
        return
    assert run("w1").ok
    other = run("w2")
    assert (other.stop, other.detail) == (Stop.REFUSED, CONFLICT) and len(store.puts) == 1


# ------------------------------------------------------------------------------------------------ 3. a tenant that is missing
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("how", sorted(OUTCOMES))
def test_a_missing_tenant_writes_nothing_over_an_existing_record(kind, how):
    site = Site(kind, store=Store(**OUTCOMES[how]))
    site.run()
    before = site.journal.snapshot()
    turned_away(site, site.run(NOBODY), REQUIRED, sends=1)
    assert site.journal.snapshot() == before


def test_a_missing_tenant_writes_nothing_over_a_reserved_write():
    site = Site()
    site.run(approve=False)
    turned_away(site, site.run(NOBODY), REQUIRED, sends=0)


@pytest.mark.parametrize("who", [NOBODY, Who(tenant_id=""), Who(tenant_id="   ")], ids=["none", "empty", "blank"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_missing_tenant_is_turned_down_with_no_record_too(kind, who):
    site = Site(kind)
    turned_away(site, site.run(who), REQUIRED, sends=0)
    assert site.journal.snapshot() == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("key,who", [("tenant_id", Who(org_id="north")), ("workspace_id", Who(tenant_id="north")),
                                     ("org_id", Who(id="north", tenant_id="north"))],
                         ids=["org_id_for_tenant_id", "tenant_id_for_workspace_id", "user_id_for_org_id"])
def test_no_other_field_stands_in_for_the_configured_one(kind, key, who):
    site = Site(kind, key=key)
    turned_away(site, site.run(who), REQUIRED, sends=0)


@pytest.mark.parametrize("who", [NOBODY, NORTH, Who(org_id="north")], ids=["no_tenant", "tenant_id", "org_id"])
@pytest.mark.parametrize("kind", KINDS)
def test_with_nothing_configured_a_request_id_is_not_taken(kind, who):
    site = Site(kind, key="")
    with pytest.raises(ValueError, match="tenant"):
        site.run(who)
    assert site.store.puts == [] and site.journal.snapshot() == [] and site.model.seen == []


def test_without_a_request_id_nothing_is_asked_of_the_tenant():
    site = Site(key="")
    assert site.run(NOBODY, request_id="").ok and len(site.store.puts) == 1


# ------------------------------------------------------------------------------------------------ 4. one declared tenant
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("how", sorted(OUTCOMES))
def test_a_declared_single_tenant_application_retries_as_one_tenant(kind, how):
    site = Site(kind, store=Store(**OUTCOMES[how]), key="", single="acme")
    site.run(NOBODY)
    again = site.run(dataclasses.replace(NOBODY, session_id="s2"))
    assert len(site.store.puts) == 1
    wanted = ((S.REFUSED, "already_done") if how == "verified" else (S.RECONCILIATION_REQUIRED, "reconciliation_required"))
    assert states(again) == [wanted]


def test_a_single_tenant_application_without_it_declared_fails_closed():
    declared, not_declared = Site(key="workspace_id", single="acme"), Site(key="workspace_id")
    assert declared.run(NOBODY).ok
    turned_away(not_declared, not_declared.run(NOBODY), REQUIRED, sends=0)


def test_naming_the_declared_tenant_is_the_same_as_naming_none():
    site = Site(key="workspace_id", single="acme")
    site.run(NOBODY)
    again = site.run(Who(workspace_id="acme"))
    assert states(again) == [(S.REFUSED, "already_done")] and len(site.store.puts) == 1


@pytest.mark.parametrize("key,who", [("", Who(org_id="north")), ("", Who(tenant_id="north")),
                                     ("workspace_id", Who(workspace_id="north")),
                                     ("workspace_id", Who(workspace_id="acme", org_id="north"))],
                         ids=["org_id", "tenant_id", "the_configured_field", "beside_the_right_one"])
def test_a_single_tenant_application_turns_down_another_tenant(key, who):
    site = Site(key=key, single="acme")
    turned_away(site, site.run(who), CONFLICT, sends=0)


@pytest.mark.parametrize("value", ["  ", 7, None, True])
def test_a_declared_tenant_is_a_name(value):
    with pytest.raises(ValueError, match="single_tenant"):
        VerificationPolicy(journal=MemoryJournal(), single_tenant=value)


# ------------------------------------------------------------------------------------------------ at the same time, and later
class Late(MemoryJournal):
    """Both runs have looked before either has written: only the write itself can tell them apart."""

    def held_by_another_tenant(self, request_key):
        return False


@pytest.mark.parametrize("kind", KINDS)
def test_the_reservation_itself_turns_the_second_tenant_down(kind):
    site = Site(kind, journal=Late())
    site.run()
    before = site.journal.snapshot()
    other = site.run(SOUTH)
    assert len(site.store.puts) == 1 and site.approver.seen == [] and site.journal.snapshot() == before
    assert not other.ok and other.completion == Completion.FAILED and CONFLICT in denials(site)
    assert "note a" not in other.text and inner(other).verification.entries == ()


def test_two_tenants_at_once_send_one_write():
    for number in range(40):
        site = Site()
        barrier, done = threading.Barrier(2), []

        def run(who):
            agent = Site(store=site.store, journal=site.journal).agent()
            barrier.wait()
            done.append(agent.run(who, TASK, request_id=f"req-{number}"))

        threads = [threading.Thread(target=run, args=(who,)) for who in (NORTH, SOUTH)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert len(done) == 2 and len(site.store.puts) == 1 and sorted(r.ok for r in done) == [False, True]


def test_the_binding_outlives_the_process(tmp_path):
    path, store = tmp_path / "journal.json", Store(**UNSETTLED["unknown"])
    with FileJournal(path) as journal:
        Site(journal=journal, store=store).run()
    with FileJournal(path) as journal:
        south, nobody, north = (Site(journal=journal, store=store) for _ in range(3))
        turned_away(south, south.run(SOUTH), CONFLICT, sends=1)
        turned_away(nobody, nobody.run(NOBODY), REQUIRED, sends=1)
        assert states(north.run()) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")] and len(store.puts) == 1


@pytest.mark.parametrize("version", [1, 2])
def test_a_journal_from_before_ids_were_held_by_the_tenant_is_refused(tmp_path, version):
    body = {"actions": [], "runs": [], **({"releases": []} if version == 2 else {})}
    document = {"format": "hermes-action-journal", "version": version,
                "sha256": hashlib.sha256(_canonical(body)).hexdigest(), "body": body}
    path = tmp_path / "old.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(JournalCorrupt):
        FileJournal(path)


# ------------------------------------------------------------------------------------------------ releasing
def release(site, actor, owner=NORTH, request_id="req-1"):
    return site.agent().release_request(actor, owner, request_id, generation=0, reason="approval_denied")


def held_site(**setup):
    site = Site(**setup)
    site.run(NOBODY if site.single else NORTH, approve=False)
    assert site.store.puts == []
    return site


@pytest.mark.parametrize("actor,owner", [(SOUTH, SOUTH), (SOUTH, NORTH), (NOBODY, NOBODY), (NOBODY, NORTH),
                                         (dataclasses.replace(OPERATOR, tenant_id="south"), NORTH)],
                         ids=["another_tenants_own", "another_tenant", "no_tenant", "no_tenant_for_north", "operator_elsewhere"])
def test_another_tenant_or_none_releases_nothing(actor, owner):
    site = held_site()
    assert why_not(release, site, actor, owner) in ("not_authorized", "nothing_held")
    assert site.journal.releases() == ()
    again = site.run()
    assert again.completion == Completion.COMPLETED and len(site.store.puts) == 1


def test_another_user_of_the_tenant_releases_nothing_of_the_first():
    site = held_site()
    assert why_not(release, site, NORTH_TOO, NORTH_TOO) == "not_authorized"
    assert why_not(site.agent().reservation, NORTH_TOO, NORTH_TOO, "req-1") == "not_authorized"
    assert site.journal.releases() == () and denials(site)[-2:] == ["not_the_holder", "not_the_holder"]


def test_another_users_refused_attempt_does_not_take_the_reservation_over():
    site = held_site()
    site.run(NORTH_TOO, key="b")
    assert why_not(release, site, NORTH_TOO, NORTH_TOO) == "not_authorized"
    assert release(site, NORTH).generation == 0


def test_an_operator_of_the_tenant_may_release_it():
    site = held_site()
    assert release(site, OPERATOR).generation == 0


@pytest.mark.parametrize("kind", KINDS)
def test_after_a_release_the_same_tenant_may_use_the_id_again(kind):
    site = held_site()
    release(site, NORTH)                    # by the application, on a planned agent
    site.kind = kind
    again = site.run(key="b")
    assert again.ok and site.store.puts == [("b", "hello")]


def test_a_released_id_is_nobodys():
    site = held_site()
    release(site, NORTH)
    assert site.run(SOUTH).ok and len(site.store.puts) == 1
    turned_away(site, site.run(), CONFLICT, sends=1)


def test_a_release_given_back_again_is_the_holders_only():
    site = held_site()
    first = release(site, NORTH)
    assert release(site, NORTH) == first
    assert why_not(release, site, NORTH_TOO, NORTH_TOO) == "not_authorized"


def test_a_declared_single_tenant_application_can_release():
    site = held_site(key="", single="acme")
    assert release(site, NOBODY, NOBODY).generation == 0
    assert site.run(NOBODY, key="b").ok and site.store.puts == [("b", "hello")]


LONG = "directory:europe-west:employees:engineering:platform:team-7:member-00000"           # ids that differ past 64


def test_two_users_whose_ids_start_alike_are_two_users():
    """The journal's records carry 64 characters of an id. Who holds a reservation is not told from those."""
    first, second = (Who(id=LONG + tail, tenant_id="north") for tail in ("-anna", "-ben"))
    site = Site()
    site.run(first, approve=False)
    assert why_not(release, site, second, second) == "not_authorized"
    assert why_not(site.agent().reservation, second, second, "req-1") == "not_authorized"
    other = site.run(second, key="b")
    assert "note a" not in other.text and [e.target for e in other.verification.entries] == ["note b"]
    assert release(site, first, owner=first).generation == 0


class Overtaken(MemoryJournal):
    """Another run of the request sends between this run's last look and its own dispatch."""
    other = None

    def dispatch(self, action_id, **kwargs):
        other, self.other = self.other, None
        if other:
            thread = threading.Thread(target=other)          # a run of its own: there is no tree inside a tree
            thread.start()
            thread.join(30)
        return super().dispatch(action_id, **kwargs)


ENDS = {**{name: (how, "reconciliation_required", Completion.UNKNOWN) for name, how in UNSETTLED.items()},
        "verified": ({}, "already_done", Completion.COMPLETED),
        "failed": ({"put": "rejects"}, "not_repeated", Completion.FAILED)}

# what the first run's own send comes to, when the run that came in was turned away
OWN_SEND = {"unknown": ("handler_failed", Completion.UNKNOWN), "unconfirmed": ("", Completion.UNCONFIRMED),
            "verified": ("", Completion.COMPLETED), "failed": ("rejected", Completion.FAILED)}


def can_get_in(kind, who):
    """Can a run that comes in as the first is about to send get a send of its own in? Only the holder's can, and only
    where the first has nobody to ask: while an approval is taken or answered, the write is that run's to send."""
    return kind != "planned" and who == NORTH


@pytest.mark.parametrize("who", [NORTH, NORTH_TOO], ids=["same user", "another user"])
@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_run_overtaken_at_its_send_is_told_what_became_of_the_other_send(kind, end, who):
    how, word, completion = ENDS[end]
    site, done = Site(kind, journal=Overtaken(), store=Store(**how)), []
    second = Site(kind, journal=site.journal, store=site.store)
    site.journal.other = lambda: done.append(second.run(who))
    first = site.run(NORTH)
    assert len(site.store.puts) == 1 and len(done) == 1
    if not can_get_in(kind, who):                       # the run that came in sent nothing and was told it is not settled
        word, completion = OWN_SEND[end]
        assert [e.error_class for e in inner(done[0]).verification.entries] == ["reconciliation_required"]
        assert done[0].completion == Completion.UNKNOWN and not done[0].ok
    assert [e.error_class for e in inner(first).verification.entries] == [word]
    assert first.completion == completion


class Held(Store):
    """The first put stays inside the handler until it is let go."""

    def __init__(self):
        super().__init__()
        self.inside, self.go = threading.Event(), threading.Event()

    def put(self, **arguments):
        self.inside.set()
        self.go.wait(30)
        return super().put(**arguments)


class Running(MemoryJournal):
    """Another run of the request is inside the handler when this run comes to send."""
    other = None

    def dispatch(self, action_id, **kwargs):
        other, self.other = self.other, None
        if other:
            self.thread = threading.Thread(target=other)
            self.thread.start()
            assert self.store.inside.wait(30)
        return super().dispatch(action_id, **kwargs)


@pytest.mark.parametrize("who", [NORTH, NORTH_TOO], ids=["same user", "another user"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_run_overtaken_by_a_send_still_going_is_not_told_it_failed(kind, who):
    if not can_get_in(kind, who):           # no send of another run can be going: it is turned away before the handler
        site, done = Site(kind, journal=Overtaken()), []
        second = Site(kind, journal=site.journal, store=site.store)
        site.journal.other = lambda: done.append((second.run(who), list(site.store.puts)))
        first = site.run(NORTH)
        (other, sent_by_then), = done
        assert sent_by_then == [] and len(site.store.puts) == 1
        assert other.completion == Completion.UNKNOWN and not other.ok and first.completion == Completion.COMPLETED
        return
    journal, store = Running(), Held()
    journal.store = store
    site, second = Site(kind, journal=journal, store=store), Site(kind, journal=journal, store=store)
    journal.other = lambda: second.run(who)
    try:
        first = site.run(NORTH)
        assert [e.error_class for e in inner(first).verification.entries] == ["reconciliation_required"]
        assert first.completion == Completion.UNKNOWN and not first.ok
    finally:
        store.go.set()
        journal.thread.join(30)
    assert len(store.puts) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_a_user_with_a_long_id_is_still_told_what_their_earlier_run_left_open(kind):
    who = Who(id=LONG + "-anna", tenant_id="north")
    site = Site(kind, store=Store(**UNSETTLED["unknown"]))
    site.run(who)
    site.store.how_put, site.store.how_get = "ok", "ok"
    again = site.run(who, key="b")
    assert len(site.store.puts) == 1 and again.completion == Completion.UNKNOWN and "note a" in again.text


@pytest.mark.parametrize("outcome", UNSETTLED)
@pytest.mark.parametrize("kind", KINDS)
def test_another_user_of_the_tenant_who_retries_leaves_the_write_for_a_person(kind, outcome):
    site = Site(kind, store=Store(**UNSETTLED[outcome]))
    site.run(NORTH)
    site.store.how_put, site.store.how_get = "ok", "ok"
    again = site.run(NORTH_TOO)
    assert len(site.store.puts) == 1 and [word for _, word in states(again)] == ["reconciliation_required"]
    assert site.journal.snapshot()[0]["current_state"] == S.RECONCILIATION_REQUIRED
