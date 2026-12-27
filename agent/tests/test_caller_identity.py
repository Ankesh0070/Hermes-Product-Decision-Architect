"""Who is asking, as the journal knows it: the caller's id and tenant, and nothing else about them. A caller may be an object
or a mapping (secbase takes both). The session, the roles and the order of the fields are not who they are.

Most of this goes through a real secbase Guard, whose tool runner is what an application hands to the agent.

Offline: the scripted model and fake tools.
"""
import json
from dataclasses import dataclass

import pytest
from test_write_truth import READ_BACK, Store, classify, plan

from hermes_agent import (Agent, Completion, ExecutionPolicy, MemoryJournal, Orchestrator, PlanPolicy, PlannedAgent,
                          RecursionPolicy, ReleaseRefused, Stop, ToolContract, Verdict, VerificationPolicy, WritePolicy,
                          WriteState)
from hermes_agent.loop import RELEASE_REFUSED, caller_key, request_key
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, say, step_fixed, use
from secbase.config.model import parse_config
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner
from secbase.guard import Guard

S = WriteState
TASK = "Do the task and report."
DONE = json.dumps({"version": 1, "parts": [{"kind": "unverified", "text": "Done."}]})
TOKEN = "zq7-session-token-4417"


def guard_for(tenant_key, sink):
    key, text = {"kind": "str", "max_len": 40}, {"kind": "str", "max_len": 200}
    auth = {"roles": ["member", "admin"], **({"tenant_key": tenant_key} if tenant_key else {})}
    return Guard(parse_config({
        "version": 1, "audit": {"sinks": ["logging"]}, "auth": auth,
        "project": {"name": "shop-project", "kind": "agent", "level": "L1", "environment": "development"},
        "tools": [{"name": "get", "access": "authenticated", "args": {"key": key}},
                  {"name": "put", "access": "role:member", "args": {"key": key, "text": text}}]}), sink=sink)


class Shop:
    """An application on a Guard: every `run` is a planned run that asks to write one note."""

    def __init__(self, tenant_key="org_id", journal=None, store=None, final=True):
        self.tenant_key, self.final = tenant_key, final
        self.store = store or Store()
        self.journal = MemoryJournal() if journal is None else journal
        self.sink = events.MemorySink()
        self.guard = guard_for(tenant_key, self.sink)
        self.runner = self.guard.tool_runner({"get": self.store.get, "put": self.store.put})

    def agent(self, key="a", approve=True):
        write = WritePolicy(classify, operation="update", rejects_cleanly=True, absence_is_final=self.final)
        policy = VerificationPolicy(mode="enforce", require_claims=True, journal=self.journal,
                                    release_permission="role:member", operator_permission="role:admin",
                                    contracts={"put": ToolContract(probe=READ_BACK, describe=lambda a: "note " + a["key"],
                                                                   write=write)})
        model = ScriptedModel([say(plan(step_fixed("s1", "put", key=key, text="hello"))), say(DONE)])
        return PlannedAgent(model, self.runner, verification=policy, approver=ScriptedApprover(approve),
                            log=self.guard.log, policy=PlanPolicy(auto_permissions=frozenset({"authenticated"})),
                            execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))

    def run(self, who, request_id="req-1", key="a", approve=True):
        return self.agent(key, approve).run(who, TASK, request_id=request_id)

    def held(self, owner, request_id="req-1"):
        return self.journal.request_entries(request_key(owner, request_id, self.journal, self.tenant_key or ""))


def user(id="u1", tenant="acme", roles=("member",), session="s1", turned=False, field="org_id"):
    """A caller as a mapping; `turned` writes the fields in the other order."""
    fields = [("id", id), (field, tenant), ("roles", list(roles)), ("session_id", session), ("token", TOKEN)]
    return {name: value for name, value in (reversed(fields) if turned else fields) if value is not None}


LATER = dict(session="s2", roles=("admin", "member"), turned=True)       # the same user, another day


@dataclass(frozen=True)
class WorkspaceUser:
    id: str
    workspace_id: object
    roles: tuple


def mapping(id, tenant, role):
    return user(id, tenant, (role,))


def workspace(id, tenant, role):
    return WorkspaceUser(id, tenant, (role,))


KINDS = {"mapping": ("org_id", mapping), "workspace": ("workspace_id", workspace)}


def states(result):
    return [(e.current_state, e.error_class) for e in result.verification.entries]


def rows(result):
    return [(e.target, e.current_state, e.error_class) for e in result.verification.entries]


def why_not(function, *args, **kwargs):
    with pytest.raises(ReleaseRefused) as stop:
        function(*args, **kwargs)
    return stop.value.why


# ------------------------------------------------------------------------------------------------ R1: who is the same caller
def test_session_roles_and_field_order_are_not_who_a_caller_is():
    journal = MemoryJournal()
    first, later = user(), user(**LATER)
    assert list(first) != list(later)
    assert caller_key(first) == caller_key(later)
    assert request_key(first, "req-1", journal, "org_id") == request_key(later, "req-1", journal, "org_id")
    assert caller_key(first) != caller_key(user("u2")) and caller_key(first) != caller_key(user(tenant="globex"))


def test_a_mapping_and_an_object_that_name_the_same_user_are_one_caller():
    @dataclass(frozen=True)
    class Person:
        id: str
        org_id: str

    assert caller_key(user()) == caller_key(Person("u1", "acme"))


UNSETTLED = [
    ("ack_lost", "crash", S.UNKNOWN_WRITE, True),
    ("ok", "crash", S.ACKNOWLEDGED_UNVERIFIED, True),
    ("silent", "ok", S.RECONCILIATION_REQUIRED, False),
    ("partial", "ok", S.PARTIALLY_COMPLETED, True),
]


@pytest.mark.parametrize("how_put,how_get,first_state,final", UNSETTLED)
def test_a_later_session_does_not_send_an_unsettled_write_again(how_put, how_get, first_state, final):
    shop = Shop(store=Store(put=how_put, get=how_get), final=final)
    first = shop.run(user())
    assert states(first)[0][0] == first_state and len(shop.store.puts) == 1
    shop.store.how_put, shop.store.how_get = "ok", "ok"
    again = shop.run(user(**LATER))
    assert len(shop.store.puts) == 1
    assert states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]
    assert again.completion == Completion.UNKNOWN and not again.ok


@pytest.mark.parametrize("request_id", ["req-1", ""])
def test_a_later_session_does_not_send_a_write_that_is_in_flight(request_id):
    seen = {}

    class Flying(Store):
        def put(self, key, text):
            if "started" not in seen:
                seen["started"] = True
                seen["again"] = shop.run(user(**LATER), request_id)
            return super().put(key, text)

    shop = Shop(store=Flying())
    shop.run(user(), request_id)
    again = seen["again"]
    assert len(shop.store.puts) == 1
    assert again.completion == Completion.UNKNOWN and not again.ok
    assert all(state != S.VERIFIED for state, _why in states(again))


@pytest.mark.parametrize("first_put,completion", [("ok", Completion.FAILED), ("ack_lost", Completion.UNKNOWN)])
def test_a_changed_intent_from_a_later_session_is_a_conflict(first_put, completion):
    shop = Shop(store=Store(put=first_put, get="crash" if first_put == "ack_lost" else "ok"))
    shop.run(user())
    shop.store.how_put, shop.store.how_get = "ok", "ok"
    again = shop.run(user(**LATER), key="b")
    assert len(shop.store.puts) == 1
    assert ("note b", S.REFUSED, "request_conflict") in rows(again)
    assert again.completion == completion and not again.ok


def test_a_later_session_gets_what_the_request_already_did():
    shop = Shop()
    first = shop.run(user())
    again = shop.run(user(**LATER))
    assert first.completion == Completion.COMPLETED and len(shop.store.puts) == 1
    assert states(again) == [(S.REFUSED, "already_done")] and again.ok


@pytest.mark.parametrize("healed", [False, True])
@pytest.mark.parametrize("how_put,how_get,first_state,final", UNSETTLED)
def test_without_a_request_id_a_later_session_is_treated_like_the_same_one(how_put, how_get, first_state, final, healed):
    """Here what was sent is there or its absence is not final: without an id it is not sent again, and the retry verifies
    nothing."""
    seen = []
    for retrier in (user(), user(**LATER)):
        shop = Shop(store=Store(put=how_put, get=how_get), final=final)
        assert states(shop.run(user(), ""))[0][0] == first_state
        if healed:
            shop.store.how_put, shop.store.how_get = "ok", "ok"
        again = shop.run(retrier, "")
        seen.append((len(shop.store.puts), states(again), again.completion, again.ok))
    assert seen[0] == seen[1]
    sends, found, completion, ok = seen[1]
    assert sends == 1 and not ok and completion in (Completion.UNKNOWN, Completion.UNCONFIRMED)
    assert all(state != S.VERIFIED for state, _why in found)


@pytest.mark.parametrize("request_id,sends,completion", [("", 2, Completion.COMPLETED), ("req-1", 1, Completion.UNKNOWN)])
def test_only_a_request_id_holds_a_lost_write_whose_absence_is_final(request_id, sends, completion):
    """The limit of running without an id: where the tool says an absent read-back is final, a write that was not known and
    is not found counts as failed, and is sent again."""
    shop = Shop(store=Store(put="lost_before", get="crash"), final=True)
    assert states(shop.run(user(), request_id))[0][0] == S.UNKNOWN_WRITE
    shop.store.how_put, shop.store.how_get = "ok", "ok"
    again = shop.run(user(**LATER), request_id)
    assert len(shop.store.puts) == sends and again.completion == completion


def test_without_a_request_id_a_changed_write_is_another_write():
    """The limit of running without an id: a retry that words the write differently is sent."""
    shop = Shop(store=Store(put="ack_lost", get="crash"))
    shop.run(user(), "")
    shop.store.how_put, shop.store.how_get = "ok", "ok"
    again = shop.run(user(**LATER), "", key="b")
    assert len(shop.store.puts) == 2 and [e.target for e in again.verification.entries] == ["note b"]


def test_without_a_request_id_a_settled_write_can_be_asked_for_again():
    """The limit of running without an id: nothing tells a retry from the user asking for the same thing twice."""
    shop = Shop()
    shop.run(user(), "")
    again = shop.run(user(**LATER), "")
    assert len(shop.store.puts) == 2 and again.completion == Completion.COMPLETED


def test_nothing_but_the_id_of_a_caller_is_written_down():
    shop = Shop()
    shop.run(user())
    kept = json.dumps(shop.journal.snapshot(), default=str)
    assert TOKEN not in kept and "session_id" not in kept
    assert {entry["principal_id"] for entry in shop.journal.snapshot()} == {"u1"}
    assert all(TOKEN not in json.dumps(event.as_dict(), default=str) for event in shop.sink.events)


@pytest.mark.parametrize("planned", [True, False], ids=["planned", "plain"])
def test_the_log_is_told_the_id_and_nothing_else_of_the_caller(planned):
    shop = Shop(store=Store(put="rejects"))
    who = user(turned=True)                                        # the token is the first thing in it
    agent = shop.agent()
    if not planned:
        agent = Agent(ScriptedModel([use(call("put", key="a", text="hello")), say(DONE)]), shop.runner, log=shop.guard.log,
                      verification=agent.verification, execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))
    assert not agent.run(who, TASK).ok
    assert shop.sink.events and {event.principal_id for event in shop.sink.events} == {"u1"}
    assert TOKEN[:8] not in json.dumps([event.as_dict() for event in shop.sink.events], default=str)


@dataclass(frozen=True)
class Nameless:
    org_id: str = "acme"
    roles: tuple = ("member",)


@pytest.mark.parametrize("who", [user(id=None), user(id=""), user(id="  "), user(id={"nested": "u1"}), user(id=True),
                                 user(tenant=["acme", "globex"]), Nameless(), user(id=object())],
                         ids=["no_id", "empty", "blank", "a_mapping", "a_bool", "two_tenants", "object_without_id", "an_address"])
def test_a_caller_who_can_not_be_told_apart_writes_nothing(who):
    shop = Shop()
    with pytest.raises(ValueError):
        shop.run(who, "req-1")
    assert shop.store.puts == [] and shop.journal.snapshot() == []
    result = shop.run(who, "")
    assert shop.store.puts == [] and not result.ok and result.completion != Completion.COMPLETED


def test_a_caller_who_can_not_be_told_apart_is_said_so_on_the_log():
    shop = Shop()
    shop.run(user(id=None), "")
    assert [e.detail["stage"] for e in shop.sink.of_type(events.INTERNAL_ERROR)] == ["agent_identity"]


def test_the_orchestrator_knows_a_later_session_too():
    store, journal = Store(put="ack_lost", get="crash"), MemoryJournal()

    def orchestrator():
        registry, key = ToolRegistry(), {"key": Param("str", max_len=40)}
        registry.register(Tool("get", "read", key, store.get))
        registry.register(Tool("put", "write", {**key, "text": Param("str", max_len=200)}, store.put))
        runner = ToolRunner(registry, authorize=lambda p, perm: perm in p["permissions"])
        policy = VerificationPolicy(mode="enforce", require_claims=True, journal=journal, single_tenant="one", contracts={
            "put": ToolContract(write=WritePolicy(classify, rejects_cleanly=True))})
        model = ScriptedModel([use(call("delegate_task", task="look around")), say("nothing there"),
                               use(call("put", key="a", text="hello")), say(DONE)])
        return Orchestrator(model, runner, policy=RecursionPolicy(child_tools=frozenset({"get"})),
                            execution=ExecutionPolicy(read_only_tools=frozenset({"get"})),
                            plan_policy=PlanPolicy(auto_permissions=frozenset({"read", "write", "agent.delegate"})),
                            verification=policy)

    def boss(session):
        return {"session_id": session, "id": "boss", "permissions": {"read", "write", "agent.delegate"}}

    first = orchestrator().run(boss("s1"), TASK, request_id="req-1")
    assert len(store.puts) == 1
    again = orchestrator().run(boss("s2"), TASK, request_id="req-1")
    assert len(store.puts) == 1 and again.completion == Completion.UNKNOWN and not again.ok
    assert journal.run_record(first.run_id).principal_id == "boss"


def test_the_orchestrators_own_record_is_under_the_tenants_key():
    """The tree holds its request until it is closed: its record has to be under the same key as its task's."""
    owner, seen, store = workspace("u1", "acme", "member"), [], Store()

    class Watch(MemoryJournal):
        def close_run(self, run_id, **what):
            if self.run_record(run_id).kind == "orchestration":          # its root task run has already ended
                seen.append(self.reservation(request_key(owner, "req-1", self, "workspace_id")).why)
            return super().close_run(run_id, **what)

    journal, registry, key = Watch(), ToolRegistry(), {"key": Param("str", max_len=40)}
    registry.register(Tool("put", "write", {**key, "text": Param("str", max_len=200)}, store.put))
    policy = VerificationPolicy(mode="enforce", require_claims=True, journal=journal, tenant_key="workspace_id",
                                contracts={"put": ToolContract(precheck=lambda who, args, view: Verdict.FAILED,
                                                               write=WritePolicy(classify, rejects_cleanly=True))})
    model = ScriptedModel([use(call("put", key="a", text="hello")), say(DONE)])
    Orchestrator(model, ToolRunner(registry, authorize=lambda p, perm: True),
                 plan_policy=PlanPolicy(auto_permissions=frozenset({"write", "agent.delegate"})),
                 verification=policy).run(owner, TASK, request_id="req-1")
    assert seen == ["run_still_running"] and store.puts == []                      # nothing sent: only the open tree holds


# ------------------------------------------------------------------------------------------------ R2: whose it is
def asks(agent, actor, owner, action_id="none"):
    """The three things an application can ask about a request id."""
    return (lambda: agent.reservation(actor, owner, "req-1"),
            lambda: agent.release_request(actor, owner, "req-1", generation=0, reason="approval_denied"),
            lambda: agent.confirm_not_sent(actor, owner, "req-1", action_id))


def held_by(kind, owner=None):
    """A request whose write a person turned down, so its id is held."""
    tenant_key, make = KINDS[kind]
    shop = Shop(tenant_key)
    owner = owner or make("u1", "acme", "member")
    shop.run(owner, approve=False)
    assert len(shop.held(owner)) == 1 and shop.store.puts == []
    return shop, make, owner


def refused_with(shop, actor, owner, why):
    before = shop.held(owner)
    seen = len(shop.sink.of_type(events.AUTHZ_DENIED))
    for ask in asks(shop.agent(), actor, owner, before[0].action_id):
        assert why_not(ask) == "not_authorized"
    denials = shop.sink.of_type(events.AUTHZ_DENIED)[seen:]
    assert [(e.detail["reason"], e.detail["why"]) for e in denials] == [("release_request", why)] * 3
    assert [e.detail["op"] for e in denials] == ["reservation", "release", "confirm_not_sent"]
    assert shop.journal.releases() == () and shop.held(owner) == before
    return denials


@pytest.mark.parametrize("who,role", [("boss", "admin"), ("u1", "member"), ("u1", "admin")])
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_another_tenant_sees_releases_and_confirms_nothing(kind, who, role):
    shop, make, owner = held_by(kind)
    denials = refused_with(shop, make(who, "globex", role), owner, "tenant_mismatch")
    assert {e.principal_id for e in denials} == {who}


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_the_same_user_id_in_another_tenant_is_turned_down(kind):
    shop, make, _owner = held_by(kind)
    other = shop.run(make("u1", "globex", "member"), key="b")
    assert shop.store.puts == [] and (other.stop, other.detail) == (Stop.REFUSED, "tenant_identity_conflict")


@pytest.mark.parametrize("tenant", [None, "", "  "], ids=["none", "empty", "blank"])
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_caller_without_a_tenant_is_nobodys_match(kind, tenant):
    shop, make, owner = held_by(kind)
    refused_with(shop, make("u1", tenant, "admin"), owner, "tenant_missing")


def without_a_tenant(shop, actor, owner):
    """A caller whose tenant is missing writes nothing under a request id, and nothing of theirs is released."""
    result = shop.run(owner)
    assert (result.stop, result.detail) == (Stop.REFUSED, "tenant_identity_required")
    assert shop.store.puts == [] and shop.journal.snapshot() == []
    seen = len(shop.sink.of_type(events.AUTHZ_DENIED))
    for ask in asks(shop.agent(), actor, owner, "no-such-action"):
        assert why_not(ask) == "not_authorized"
    assert [e.detail["why"] for e in shop.sink.of_type(events.AUTHZ_DENIED)[seen:]] == ["tenant_missing"] * 3


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_an_owner_without_a_tenant_is_matched_by_no_tenant(kind):
    shop, make = Shop(KINDS[kind][0]), KINDS[kind][1]
    without_a_tenant(shop, make("boss", "acme", "admin"), make("u1", None, "member"))


@pytest.mark.parametrize("who", ["u1", "boss"])
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_two_callers_without_a_tenant_are_not_in_one_tenant(kind, who):
    shop, make = Shop(KINDS[kind][0]), KINDS[kind][1]
    without_a_tenant(shop, make(who, None, "admin"), make("u1", None, "member"))


def test_the_tenant_the_guard_names_has_to_be_there_on_both_sides():
    """Both say the same org, and the file says the tenant is the workspace."""
    without_a_tenant(Shop("workspace_id"), user("boss", roles=("admin",)), user())


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_caller_who_can_not_be_told_apart_releases_nothing(kind):
    shop, make, owner = held_by(kind)
    refused_with(shop, make("", "acme", "admin"), owner, "identity")
    for ask in asks(shop.agent(), make("boss", "acme", "admin"), make("", "acme", "member")):
        assert why_not(ask) == "not_authorized"
    assert shop.journal.releases() == () and len(shop.held(owner)) == 1


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_role_is_still_needed_inside_the_tenant(kind):
    shop, make, owner = held_by(kind)
    refused_with(shop, make("someone", "acme", "member"), owner, "permission")


@pytest.mark.parametrize("who,role", [("u1", "member"), ("ops", "admin")])
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_the_same_tenant_may_release(kind, who, role):
    shop, make, owner = held_by(kind)
    agent = shop.agent()
    actor = make(who, "acme", role)
    held = agent.reservation(actor, owner, "req-1")
    record = agent.release_request(actor, owner, "req-1", generation=held.generation, reason="approval_denied")
    assert record.by == who and shop.journal.releases() == (record,) and shop.held(owner) == ()
    assert shop.sink.of_type(events.AUTHZ_DENIED) == [] and shop.sink.of_type(RELEASE_REFUSED) == []


def test_the_caller_may_release_from_a_later_session():
    shop = Shop()
    shop.run(user(), approve=False)
    record = shop.agent().release_request(user(**LATER), user(), "req-1", generation=0, reason="approval_denied")
    assert record.by == "u1"
    again = shop.run(user(**LATER), key="b")
    assert again.completion == Completion.COMPLETED and shop.store.puts == [("b", "hello")]


def test_an_application_without_a_guard_names_its_tenant_key_in_the_policy():
    store, journal = Store(), MemoryJournal()
    registry, key = ToolRegistry(), {"key": Param("str", max_len=40)}
    registry.register(Tool("put", "write", {**key, "text": Param("str", max_len=200)}, store.put))
    runner = ToolRunner(registry, authorize=lambda p, perm: perm in ("write", "operate"))
    policy = VerificationPolicy(mode="enforce", require_claims=True, journal=journal, operator_permission="operate",
                                tenant_key="workspace_id", contracts={"put": ToolContract(write=WritePolicy(classify))})
    owner, other = workspace("u1", "acme", "member"), workspace("u1", "globex", "member")
    assert request_key(owner, "req-1", journal, "workspace_id") != request_key(other, "req-1", journal, "workspace_id")
    Agent(ScriptedModel([use(call("put", key="a", text="hello")), say(DONE)]), runner, verification=policy).run(
        owner, TASK, request_id="req-1")
    assert len(journal.request_entries(request_key(owner, "req-1", journal, "workspace_id"))) == 1
    agent = Agent(ScriptedModel([say(DONE)]), runner, verification=policy)
    assert why_not(agent.reservation, other, owner, "req-1") == "not_authorized"
    assert agent.reservation(owner, owner, "req-1").why == "dispatched"


@pytest.mark.parametrize("tenant_key", ["id", "Org", "a b", 7, None])
def test_a_tenant_key_is_a_field_name(tenant_key):
    with pytest.raises(ValueError):
        VerificationPolicy(journal=MemoryJournal(), tenant_key=tenant_key)


@pytest.mark.parametrize("how_put,release_args,why", [
    ("ok", {}, "dispatched"),
    ("ok", {"request_id": "bad id"}, "bad_request"),
    ("ok", {"request_id": "req-9"}, "nothing_held"),
    (None, {"generation": 3}, "unknown_generation"),
    (None, {"reason": "because"}, "bad_request"),
])
def test_every_refused_release_is_on_the_audit_record(how_put, release_args, why):
    shop = Shop(store=Store(put=how_put or "ok"))
    shop.run(user(), approve=how_put is not None)
    asked = {"request_id": "req-1", "generation": 0, "reason": "user_cancelled", **release_args}
    stop = why_not(shop.agent().release_request, user(), user(), asked["request_id"], generation=asked["generation"],
                   reason=asked["reason"])
    (event,) = shop.sink.of_type(RELEASE_REFUSED)
    assert (event.detail["why"], event.detail["op"], event.principal_id) == (stop, "release", "u1")
    assert stop == why and shop.journal.releases() == ()
    assert TOKEN not in json.dumps(event.as_dict())


def bare(shop, **settings):
    """An agent on the shop's runner, given no log."""
    policy = VerificationPolicy(journal=shop.journal, contracts={"put": ToolContract(write=WritePolicy(classify))},
                                **settings)
    return Agent(ScriptedModel([say("hello")]), shop.runner, verification=policy,
                 execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))


def test_a_refused_release_is_recorded_when_the_agent_was_given_no_log():
    shop = Shop()
    shop.run(user(), approve=False)
    agent = bare(shop, operator_permission="role:admin")
    assert why_not(agent.reservation, user("boss", "globex", ("admin",)), user(), "req-1") == "not_authorized"
    (event,) = shop.sink.of_type(events.AUTHZ_DENIED)
    assert (event.principal_id, event.detail["why"], event.detail["owner"]) == ("boss", "tenant_mismatch", "u1")


def test_the_policy_and_the_guard_may_not_name_different_tenant_keys():
    shop = Shop("org_id")
    with pytest.raises(ValueError, match="different tenant keys"):
        bare(shop, tenant_key="workspace_id")
    bare(shop, tenant_key="org_id")
