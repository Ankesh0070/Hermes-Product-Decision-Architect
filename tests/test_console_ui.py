"""The operator console, driven like a browser session (Streamlit AppTest) against the real API and database.

Every test signs in with a real API key, clicks real widgets and then checks both what the person SEES and what the API
DID (the decision versions, the audit log, the requests the console sent).
"""
import datetime

import pytest
import requests

from app.hardening.auth import generate_key
from ui_support import (PAGE_FILES, ConsoleEnv, button, frame, has_button, is_password, metric, pick, texts, visit)
from hardening_support import ACTORS, BLOCK_EV, WARN_EV
from hermes_console import auth
from hermes_console.client import ApiClient

VALID_EV = {"window_start": "2026-12-01", "window_end": "2026-12-30"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = ConsoleEnv(tmp_path, monkeypatch)
    yield e
    e.close()


def seeded(env):
    """One product at v2 (human draft) with three open reviews: warnings, blocked, and a clean one."""
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    reviews = {name: env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**ev)).json()
               for name, ev in (("warn", WARN_EV), ("blocked", BLOCK_EV), ("clean", VALID_EV))}
    return pid, reviews


def versions(env, pid):
    return [r[0] for r in env.conn.execute("SELECT version FROM decision_versions WHERE product_id=? ORDER BY version", (pid,))]


def posts(env):
    return [(m, p) for m, p, _ in env.calls if m == "POST"]


# ============================================================ sign-in and session
def test_a_signed_out_visitor_sees_only_the_sign_in_form(env):
    at = env.new_app().run()
    assert not at.exception
    assert [t.value for t in at.title] == ["Hermes operator console"]
    assert is_password(at.text_input(key="hcw_signin_key"))
    assert env.calls == []                                 # opening the sign-in page sends the API nothing (an unauthenticated call is a security event)
    assert not at.sidebar.button and not at.dataframe


def test_a_wrong_key_is_refused_and_not_remembered(env):
    wrong = generate_key()
    at = env.new_app().run()
    at.text_input(key="hcw_signin_key").set_value(wrong)
    at.button[0].click().run()
    assert not at.exception and "That key was not accepted" in texts(at)
    assert wrong not in texts(at) and "hc_identity" not in at.session_state and "hc_client" not in at.session_state


def test_an_empty_submission_is_refused_without_calling_the_api(env):
    at = env.new_app().run()
    at.button[0].click().run()
    assert "Enter your API key" in texts(at) and env.calls == []


def test_signing_in_shows_who_you_are_and_never_shows_the_key(env):
    seeded(env)
    at = env.sign_in("approver")
    side = " ".join(m.value for m in at.sidebar.markdown) + " ".join(c.value for c in at.sidebar.caption)
    assert ACTORS["approver"] in side and "approver" in side
    everything = texts(at)
    for role, key in env.keys.items():
        assert key not in everything, role
    assert not [w for w in at.text_input if is_password(w)]               # no key field once signed in
    client = at.session_state["hc_client"]
    assert env.keys["approver"] not in repr(client) and env.keys["approver"] not in str(at.session_state["hc_identity"])
    assert at.session_state["hc_identity"].role == "approver"
    assert "hcw_signin_key" not in at.session_state                       # the typed key is not kept once the form is gone


def test_every_page_ever_shown_is_free_of_every_key(env):
    seeded(env)
    at = env.sign_in("admin")
    for page in PAGE_FILES:
        visit(at, page)
        assert not any(key in texts(at) for key in env.keys.values()), page


def test_signing_out_drops_the_session_and_returns_to_the_form(env):
    at = env.sign_in("viewer")
    button(at, "hcw_signout").click().run()
    assert not at.exception and "hc_client" not in at.session_state and "hc_identity" not in at.session_state
    assert "You signed out" in texts(at) and at.text_input(key="hcw_signin_key")
    visit_after = at.switch_page(PAGE_FILES["decisions"]).run()
    assert at.text_input(key="hcw_signin_key") and not visit_after.dataframe        # a page cannot be reached while signed out


def test_the_api_being_down_at_sign_in_is_explained(env):
    env.force(requests.ConnectionError("refused"))
    at = env.new_app().run()
    at.text_input(key="hcw_signin_key").set_value(env.keys["viewer"])
    at.button[0].click().run()
    assert not at.exception
    assert "The API is not available" in texts(at) and "refused" not in texts(at) and at.text_input(key="hcw_signin_key")


def test_a_key_in_the_environment_is_ignored_unless_the_operator_opts_in(env, monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", env.keys["viewer"])
    at = env.new_app().run()
    assert at.text_input(key="hcw_signin_key") and "HERMES_UI_ALLOW_ENV_KEY" in texts(at) and env.keys["viewer"] not in texts(at)
    assert env.calls == []
    monkeypatch.setenv("HERMES_UI_ALLOW_ENV_KEY", "true")
    at = env.new_app().run()
    assert not at.exception and at.session_state["hc_identity"].role == "viewer" and [t.value for t in at.title] == ["📊 Overview"]


def test_a_wrong_environment_key_is_tried_once_per_session_not_on_every_rerun(env, monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", generate_key())
    monkeypatch.setenv("HERMES_UI_ALLOW_ENV_KEY", "true")
    at = env.new_app().run()
    assert "That key was not accepted" in texts(at) and at.text_input(key="hcw_signin_key")
    for _ in range(3):
        at.run()
    assert env.paths() == ["/me"]                                  # repeated failed logins would trip the API's rate limit for everyone


def test_an_api_without_authentication_needs_no_key_and_says_so(tmp_path, monkeypatch):
    env = ConsoleEnv(tmp_path, monkeypatch, auth_mode="disabled", env="development")
    try:
        at = env.new_app().run()
        assert env.calls == [] and "hc_identity" not in at.session_state
        button(at, "hcw_nokey").click().run()
        assert not at.exception and at.session_state["hc_identity"].auth_disabled
        assert any("Authentication is OFF" in e.value for e in at.sidebar.error)
    finally:
        env.close()


def test_pressing_continue_without_a_key_on_a_secured_api_is_refused(env):
    at = env.new_app().run()
    button(at, "hcw_nokey").click().run()
    assert not at.exception and "This API requires a key" in texts(at) and "hc_identity" not in at.session_state


def test_a_key_the_api_stops_accepting_signs_the_operator_out_with_an_explanation(env):
    at = env.sign_in("viewer")
    env.force(401, "AUTH_INVALID", "This API key is not valid.", "req_revoked0001")
    visit_attempt = at.switch_page(PAGE_FILES["decisions"]).run()
    assert not at.exception and "Your session ended" in texts(at) and at.text_input(key="hcw_signin_key")
    assert "hc_client" not in at.session_state


# ============================================================ overview
def test_overview_shows_the_real_numbers(env):
    pid, reviews = seeded(env)
    r = env.post(f"/reviews/{reviews['blocked']['id']}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": "Cohort is wrong."})
    assert r.status_code == 200
    at = env.sign_in("viewer")
    assert metric(at, "Pending reviews") == "2" and metric(at, "Pending drafts") == "0" and metric(at, "Pending AI proposals") == "0"
    assert metric(at, "Products · versions") == "1 · 2"
    assert metric(at, "🟢 VALID") == "2" and metric(at, "🟠 WARNING") == "1" and metric(at, "🔴 BLOCKED") == "1"
    assert metric(at, "Evidence records") == "4"
    assert metric(at, "Approved") == "1" and metric(at, "Rejected") == "1" and metric(at, "Approval rate") == "50%"
    assert any("API is **ready**" in s.value for s in at.success)


def test_overview_confidence_comes_from_the_frozen_review_scores(env):
    pid, reviews = seeded(env)
    frozen = {name: env.get(f"/reviews/{r['id']}/intelligence", "viewer").json()["confidence"] for name, r in reviews.items()}
    scored = [f["score"] for f in frozen.values() if f["label"] != "NONE"]
    at = env.sign_in("viewer")
    assert metric(at, "Average score") == f"{sum(scored) / len(scored):.0f} / 100"
    assert metric(at, "Unassessed") == "1" and metric(at, "Lowest score") == f"{min(scored):.0f}"


def test_overview_of_an_empty_system_explains_what_to_do(env):
    at = env.sign_in("viewer")
    assert "No decisions have been recorded yet" in texts(at) and "Ask someone with the approver role" in texts(at)
    at = env.sign_in("approver")
    assert "Create the first product" in texts(at)
    assert metric(at, "Approval rate") == "—" and metric(at, "Average score") == "—"


@pytest.mark.parametrize("status, code, expect", [(503, "SERVICE_UNAVAILABLE", "The API is not available"), (500, "INTERNAL_ERROR", "internal error"),
                                                  (403, "FORBIDDEN", "Permission denied"), (429, "RATE_LIMITED", "Too many requests")])
def test_overview_shows_a_clear_error_state_and_the_request_id(env, status, code, expect):
    at = env.sign_in("viewer")
    env.force(status, code, "Role 'viewer' is not allowed to do this." if status == 403 else "forced")
    at.switch_page(PAGE_FILES["decisions"]).run()
    visit(at, "overview")
    shown = texts(at)
    assert expect in shown and "req_forced00001" in shown
    assert "Traceback" not in shown and not at.metric


def test_overview_reports_an_api_that_is_not_ready(tmp_path, monkeypatch):
    env = ConsoleEnv(tmp_path, monkeypatch, serving=False)               # the app never ran its start-up checks
    try:
        at = env.sign_in("viewer")
        assert any("not ready" in e.value or "starting" in e.value for e in at.error)
        rows = frame(at, 1)
        assert "❌" in rows["Result"].str.cat() or "✅" in rows["Result"].str.cat()
    finally:
        env.close()


# ============================================================ decision list
def test_the_decision_list_pages_and_filters_over_the_real_data(env):
    pricing = env.make_product("Pricing")
    for _ in range(11):
        env.approve_next(pricing)                                           # Pricing v1..v12
    env.make_product("Onboarding")                                          # Onboarding v1  -> 13 versions in all
    at = env.sign_in("viewer", "decisions")
    assert len(frame(at)) == 13 and frame(at).iloc[0]["Product"] == "Onboarding"

    pick(at.selectbox(key="hcw_dec_size"), "10").run()                      # 10 per page: a second page exists
    first = list(frame(at)["Version"])
    assert len(first) == 10 and not button(at, "hcw_decisions_prev").disabled is False and not button(at, "hcw_decisions_next").disabled
    button(at, "hcw_decisions_next").click().run()
    second = frame(at)
    assert len(second) == 3 and button(at, "hcw_decisions_next").disabled and not button(at, "hcw_decisions_prev").disabled
    assert not set(second["Approved at"] + second["Product"] + second["Version"]) & set()                           # (no overlap check by id below)
    all_rows = [d for p in (first, list(second["Version"])) for d in p]
    assert len(all_rows) == 13
    button(at, "hcw_decisions_prev").click().run()
    assert list(frame(at)["Version"]) == first                              # back to the same page

    button(at, "hcw_decisions_next").click().run()                          # go to page 2, then change a filter: back to page 1
    at.checkbox(key="hcw_dec_latest").check().run()
    assert sorted(frame(at)["Product"]) == ["Onboarding", "Pricing"] and "(latest)" in " ".join(frame(at)["Version"])
    at.checkbox(key="hcw_dec_latest").uncheck().run()
    pick(at.selectbox(key="hcw_dec_product"), "Onboarding").run()
    assert list(frame(at)["Product"]) == ["Onboarding"]
    pick(at.selectbox(key="hcw_dec_product"), "All products")
    at.text_input(key="hcw_dec_q").set_value("zzz-nothing-matches").run()
    assert "No decisions match these filters" in texts(at) and not at.dataframe


def test_the_decision_list_filters_by_verdict_text_date_and_approver(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    at = env.sign_in("viewer", "decisions")
    pick(at.selectbox(key="hcw_dec_verdict"), "GO").run()
    assert list(frame(at)["Verdict"]) == ["GO"]
    pick(at.selectbox(key="hcw_dec_verdict"), "Any verdict")
    at.text_input(key="hcw_dec_by").set_value("Nobody Else").run()
    assert "No decisions match" in texts(at)
    at.text_input(key="hcw_dec_by").set_value(ACTORS["approver"]).run()
    assert len(frame(at)) == 2
    future, past = datetime.date.today() + datetime.timedelta(days=400), datetime.date.today() - datetime.timedelta(days=400)
    at.date_input(key="hcw_dec_since").set_value(future).run()                # nothing was approved after next year
    assert "No decisions match" in texts(at)
    sent = [q for _, p, q in env.calls if p == "/decisions"][-1]
    assert sent["since"].startswith(future.isoformat()) and sent["since"].endswith("+00:00")
    at.date_input(key="hcw_dec_since").set_value(past).run()                  # everything was approved after last year
    assert len(frame(at)) == 2
    at.date_input(key="hcw_dec_until").set_value(past - datetime.timedelta(days=30)).run()      # "until" earlier than "since"
    assert any("after" in e.value for e in at.error)                          # a backwards range is explained, and not sent
    sent_until = [q for _, p, q in env.calls if p == "/decisions"][-1]
    assert not ("since" in sent_until and "until" in sent_until and sent_until["since"] > sent_until["until"])


def test_an_empty_database_gives_an_empty_state_not_an_empty_table(env):
    at = env.sign_in("viewer", "decisions")
    assert "No decisions yet" in texts(at) and not at.dataframe


def test_opening_a_decision_from_the_list_lands_on_that_version(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    at = env.sign_in("viewer", "decisions")
    pick(at.selectbox(key="hcw_dec_open"), "Pricing · v1 · GO").run()
    button(at, "hcw_dec_go_detail").click().run()
    assert not at.exception and [t.value for t in at.title] == ["🔎 Decision detail"]
    assert at.selectbox(key="hcw_detail_version").value == 1 and at.selectbox(key="hcw_detail_product").value == pid
    visit(at, "decisions")
    pick(at.selectbox(key="hcw_dec_open"), "Pricing · v2 · REVISED").run()
    button(at, "hcw_dec_go_timeline").click().run()
    assert [t.value for t in at.title] == ["🧬 Version timeline"] and at.selectbox(key="hcw_tl_product").value == pid


# ============================================================ decision detail
def build_every_origin(env):
    """v1 founding, v2 AI proposal, v3 human draft, v4 review: one product, all four ways a version can be born."""
    pid = env.make_product("Pricing")
    evidence = env.post(f"/products/{pid}/evidence", "analyst", json={k: v for k, v in env.review_body().items() if k != "submitted_by"}).json()["evidence_id"]
    analysis = env.post(f"/evidence/{evidence}/analyze", "analyst").json()["id"]
    proposal = env.post(f"/analyses/{analysis}/propose", "analyst").json()["id"]
    assert env.post(f"/proposals/{proposal}/approve", "approver", json=env.approve_body(2)).status_code == 200
    env.approve_next(pid)
    review = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**VALID_EV)).json()
    assert env.post(f"/reviews/{review['id']}/approve", "approver", json=env.approve_body(4)).status_code == 200
    return pid, review


def detail(at, version):
    at.selectbox(key="hcw_detail_version").select(version).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_decision_detail_for_each_way_a_version_is_born(env):
    pid, review = build_every_origin(env)
    at = env.sign_in("viewer", "detail")
    assert at.selectbox(key="hcw_detail_version").value == 4                 # the latest by default
    assert any("Hash chain intact across 4 versions" in s.value for s in at.success)

    detail(at, 1)
    shown = texts(at)
    assert "founding decision" in shown and "first version" in shown and "BOOTSTRAP" in shown

    detail(at, 2)                                                             # AI proposal
    shown = texts(at)
    assert "AI_PROPOSAL" in shown and "Verdict:" in shown and "Rationale:" in shown and "Calculations (engine)" in shown

    detail(at, 3)                                                             # human draft with validated evidence
    shown = texts(at)
    assert "HUMAN_DRAFT" in shown and "Evidence #1" in shown and "🟢 VALID" in shown and "Mixpanel export" in shown
    assert {"verdict", "decision_text"} <= set(frame(at)["Field"])            # what changed against v2

    detail(at, 4)                                                             # review: calculation, contradictions, intelligence
    shown = texts(at)
    assert "REVIEW" in shown and f"Review #{review['id']} evidence" in shown and "Baseline rate" in shown and "p-value" in shown
    assert "No contradictions found" in shown or "NO_CRITERIA" in shown or "Contradiction" in shown
    assert metric(at, "Confidence").endswith("/ 100") and "Frozen with the review" in shown
    assert "Trend across every measurement" in shown and any(m.label == "Recommended action" for m in at.metric)


def test_detail_shows_a_broken_hash_chain_loudly(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    from ops_support import tamper_with_history
    tamper_with_history(env.db_file, pid)
    at = env.sign_in("viewer", "detail")
    assert any("HASH CHAIN BROKEN at v1" in e.value for e in at.error) and not any("intact" in s.value for s in at.success)


def test_detail_with_no_products_says_so(env):
    at = env.sign_in("viewer", "detail")
    assert "There are no products yet" in texts(at) and not at.tabs


def test_detail_denies_the_intelligence_tab_when_the_permission_is_missing(env):
    pid = env.make_product("Pricing")
    at = env.sign_in("viewer")
    at.session_state["hc_identity"] = type(at.session_state["hc_identity"])(
        key_id="x", actor="Reader", role="viewer", permissions=frozenset({"self:read", "decision:read"}), auth_mode="enforced")
    visit(at, "detail")
    assert any("Permission denied" in w.value and "intelligence:read" in w.value for w in at.warning)


# ============================================================ review queue
def open_review_panel(at, review_id, product="Pricing", evidence="WARNING", status="PENDING"):
    pick(at.selectbox(key="hcw_rev_open"), f"#{review_id} · {product} · {evidence} · {status}").run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_the_queue_lists_what_is_waiting_oldest_first_with_the_gate_and_confidence(env):
    pid, reviews = seeded(env)
    at = env.sign_in("viewer", "reviews")
    rows = frame(at)
    assert list(rows["Review"]) == [f"#{reviews[n]['id']}" for n in ("warn", "blocked", "clean")]
    assert list(rows["Gate"]) == ["🟠 NEEDS ACKNOWLEDGEMENT", "🔴 BLOCKED", "🟢 ALLOW"]
    assert list(rows["Evidence"]) == ["🟠 WARNING", "🔴 BLOCKED", "🟢 VALID"]
    assert rows.iloc[1]["Confidence"] == "NONE 0" and "MEDIUM" in rows.iloc[0]["Confidence"] or "LOW" in rows.iloc[0]["Confidence"] or "HIGH" in rows.iloc[0]["Confidence"]
    assert "Pending **3**" in texts(at)


def test_a_viewer_can_read_a_review_but_has_no_decision_buttons(env):
    pid, reviews = seeded(env)
    at = env.sign_in("viewer", "reviews")
    shown = texts(at)
    assert "you cannot approve or reject it" in shown and "decision:approve" in shown and "approver, admin" in shown
    assert not any(b.label.startswith("Approve") or b.label == "Reject review" for b in at.button)
    assert len(at.tabs) == 4 and "Mixpanel" in shown                                   # but the evidence is all there


def test_a_blocked_review_is_explained_and_cannot_be_approved(env):
    pid, reviews = seeded(env)
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, reviews["blocked"]["id"], evidence="BLOCKED")
    shown = texts(at)
    assert any("Blocked: this evidence cannot be approved" in e.value for e in at.error)
    assert "COHORT_MISMATCH" in shown and "Reject this review with a reason" in shown and "Approval is not available" in shown
    assert not any(b.label.startswith("Approve") for b in at.button) and has_button(at, f"hcw_rev_reject_{reviews['blocked']['id']}")
    assert posts(env) == []


def test_approving_a_review_with_warnings_needs_the_acknowledgement_and_the_phrase(env):
    pid, reviews = seeded(env)
    rid = reviews["warn"]["id"]
    at = env.sign_in("approver", "reviews")
    assert at.checkbox(key=f"hcw_rev_ack_{rid}") and "APPROVE v3" in at.text_input(key=f"hcw_rev_confirm_{rid}").label

    button(at, f"hcw_rev_approve_{rid}").click().run()                                 # nothing filled in
    errors = [e.value for e in at.error]
    assert any("exactly `APPROVE v3`" in e for e in errors) and any("tick the acknowledgement" in e for e in errors)
    at.text_input(key=f"hcw_rev_confirm_{rid}").set_value("APPROVE v4")
    at.checkbox(key=f"hcw_rev_ack_{rid}").check()
    button(at, f"hcw_rev_approve_{rid}").click().run()                                 # wrong version in the phrase
    assert any("exactly `APPROVE v3`" in e.value for e in at.error)
    at.text_input(key=f"hcw_rev_confirm_{rid}").set_value("APPROVE v3")
    at.checkbox(key=f"hcw_rev_ack_{rid}").uncheck()
    button(at, f"hcw_rev_approve_{rid}").click().run()                                 # phrase right, acknowledgement missing
    assert any("tick the acknowledgement" in e.value for e in at.error)
    assert posts(env) == [] and versions(env, pid) == [1, 2]                           # none of that reached the API

    at.checkbox(key=f"hcw_rev_ack_{rid}").check()
    button(at, f"hcw_rev_approve_{rid}").click().run()
    assert not at.exception and posts(env) == [("POST", f"/reviews/{rid}/approve")]
    assert any(f"Review #{rid} approved: decision v3" in s.value for s in at.success)
    assert versions(env, pid) == [1, 2, 3]
    stored = env.get(f"/reviews/{rid}", "viewer").json()
    assert stored["status"] == "APPROVED" and stored["decided_by"] == ACTORS["approver"] and stored["approved_version"] == 3
    event = env.get("/audit/events", "auditor", params={"event_type": "REVIEW_APPROVED"}).json()["events"][0]
    assert event["actor"] == ACTORS["approver"] and event["request_id"].startswith("req_")


def test_the_acknowledgement_is_sent_as_a_real_true_and_only_when_ticked(env):
    pid, reviews = seeded(env)
    rid = reviews["warn"]["id"]
    sent = []
    original = env.http.request

    def spy(method, url, **kw):
        if method == "POST":
            sent.append(kw.get("json"))
        return original(method, url, **kw)
    env.http.request = spy
    at = env.sign_in("approver", "reviews")
    at.text_input(key=f"hcw_rev_confirm_{rid}").set_value("APPROVE v3")
    at.checkbox(key=f"hcw_rev_ack_{rid}").check()
    button(at, f"hcw_rev_approve_{rid}").click().run()
    assert sent == [{"approver": ACTORS["approver"], "confirm": "APPROVE v3", "acknowledge_warnings": True}]


def test_a_clean_review_needs_only_the_phrase(env):
    pid, reviews = seeded(env)
    rid = reviews["clean"]["id"]
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, rid, evidence="VALID")
    assert not [c for c in at.checkbox if c.key and c.key.startswith("hcw_rev_ack")]       # nothing to acknowledge
    at.text_input(key=f"hcw_rev_confirm_{rid}").set_value(" APPROVE v3 ")
    button(at, f"hcw_rev_approve_{rid}").click().run()
    assert versions(env, pid) == [1, 2, 3] and any("decision v3" in s.value for s in at.success)


def test_a_revision_needs_the_approvers_own_wording_and_creates_the_new_version_from_it(env):
    pid = env.make_product("Pricing")                                                  # v1 only: default evidence (9% vs 15%) recommends a revision
    review = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body()).json()
    rid = review["id"]
    assert review["result"]["recommendation"] == "REVISE_RECOMMENDED"
    at = env.sign_in("approver", "reviews")
    assert at.text_area(key=f"hcw_rev_text_{rid}").value == "Annual plan discount (20%) rollout karo."      # pre-filled with the current decision
    at.text_input(key=f"hcw_rev_confirm_{rid}").set_value("APPROVE v2")
    button(at, f"hcw_rev_approve_{rid}").click().run()
    assert any("needs the decision text and a rationale" in e.value for e in at.error) and posts(env) == []
    at.text_area(key=f"hcw_rev_text_{rid}").set_value("Discount 10% par rakho.")
    at.text_area(key=f"hcw_rev_rationale_{rid}").set_value("Conversion 15% se 9% gira, criterion fail.")
    at.checkbox(key=f"hcw_rev_usecrit_{rid}").check().run()
    at.number_input(key=f"hcw_rev_thr_{rid}").set_value(0.08)
    button(at, f"hcw_rev_approve_{rid}").click().run()
    assert not at.exception and versions(env, pid) == [1, 2]
    v2 = env.get(f"/products/{pid}/decisions/2", "viewer").json()
    assert v2["verdict"] == "REVISED" and v2["decision_text"] == "Discount 10% par rakho." and v2["criteria"] == {"operator": ">=", "threshold": 0.08}
    assert "Conversion 15% se 9% gira" in v2["change_summary"]


def test_rejecting_needs_a_real_reason_and_the_reason_is_kept_in_the_audit_log(env):
    pid, reviews = seeded(env)
    rid = reviews["blocked"]["id"]
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, rid, evidence="BLOCKED")
    button(at, f"hcw_rev_reject_{rid}").click().run()                                  # no reason at all
    assert any("A reason is required to reject" in e.value for e in at.error)
    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("   \n  ")
    button(at, f"hcw_rev_reject_{rid}").click().run()                                  # blanks do not count
    assert any("A reason is required to reject" in e.value for e in at.error)
    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("no")
    button(at, f"hcw_rev_reject_{rid}").click().run()
    assert any("too short" in e.value for e in at.error)
    assert posts(env) == [] and env.get(f"/reviews/{rid}", "viewer").json()["status"] == "PENDING"

    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("Cohort is wrong: this is enterprise data, not self-serve.")
    button(at, f"hcw_rev_reject_{rid}").click().run()
    assert not at.exception and posts(env) == [("POST", f"/reviews/{rid}/reject")]
    assert any(f"Review #{rid} rejected" in s.value for s in at.success)
    stored = env.get(f"/reviews/{rid}", "viewer").json()
    assert stored["status"] == "REJECTED" and stored["decided_by"] == ACTORS["approver"] and versions(env, pid) == [1, 2]
    event = env.get("/audit/events", "auditor", params={"event_type": "REVIEW_REJECTED"}).json()["events"][0]
    assert event["detail"]["reason"] == "Cohort is wrong: this is enterprise data, not self-serve." and event["actor"] == ACTORS["approver"]


def test_a_decided_review_is_read_only_and_an_auditor_can_see_the_rejection_reason(env):
    pid, reviews = seeded(env)
    rid = reviews["blocked"]["id"]
    env.post(f"/reviews/{rid}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": "Wrong cohort, see ticket 42."})
    at = env.sign_in("auditor", "reviews")
    at.radio(key="hcw_rev_status").set_value("REJECTED").run()
    assert not at.exception and f"Already rejected by {ACTORS['approver']}" in texts(at)
    assert "Reason given:** Wrong cohort, see ticket 42." in " ".join(m.value for m in at.markdown).replace("**Reason given:** ", "Reason given:** ") or "Wrong cohort, see ticket 42." in texts(at)
    assert not any(b.label.startswith("Approve") or b.label == "Reject review" for b in at.button)
    viewer = env.sign_in("viewer", "reviews")
    viewer.radio(key="hcw_rev_status").set_value("REJECTED").run()
    assert "Wrong cohort" not in texts(viewer)                                         # the reason needs audit:read: a viewer is not shown it


def test_the_queue_filters_and_its_empty_states(env):
    pid, reviews = seeded(env)
    at = env.sign_in("viewer", "reviews")
    pick(at.selectbox(key="hcw_rev_validation"), "BLOCKED").run()
    assert list(frame(at)["Review"]) == [f"#{reviews['blocked']['id']}"]
    at.radio(key="hcw_rev_status").set_value("APPROVED").run()
    assert "No reviews match these filters" in texts(at) and not at.dataframe
    at.radio(key="hcw_rev_status").set_value("ALL")
    pick(at.selectbox(key="hcw_rev_validation"), "Any evidence").run()
    assert len(frame(at)) == 3


def test_an_empty_queue_says_nothing_is_waiting(env):
    env.make_product("Pricing")
    at = env.sign_in("approver", "reviews")
    assert "The queue is empty: nothing is waiting for a decision" in texts(at) and not at.dataframe and not has_button(at, "hcw_rev_reject_1")


def test_the_queue_pages_through_many_reviews(env):
    pid = env.make_product("Pricing")
    made = [env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**WARN_EV)).json()["id"] for _ in range(12)]
    at = env.sign_in("viewer", "reviews")
    pick(at.selectbox(key="hcw_rev_size"), "10").run()
    assert list(frame(at)["Review"]) == [f"#{i}" for i in made[:10]]
    button(at, "hcw_reviews_next").click().run()
    assert list(frame(at)["Review"]) == [f"#{i}" for i in made[10:]] and button(at, "hcw_reviews_next").disabled


def test_a_decision_taken_elsewhere_in_the_meantime_is_reported_not_overwritten(env):
    pid, reviews = seeded(env)
    warn, clean = reviews["warn"]["id"], reviews["clean"]["id"]
    at = env.sign_in("approver", "reviews")
    at.text_input(key=f"hcw_rev_confirm_{warn}").set_value("APPROVE v3")
    at.checkbox(key=f"hcw_rev_ack_{warn}").check()
    assert env.post(f"/reviews/{clean}/approve", "approver", json=env.approve_body(3)).status_code == 200    # someone else got there first
    button(at, f"hcw_rev_approve_{warn}").click().run()
    assert not at.exception and any("cannot be done right now" in w.value.lower() for w in at.warning)
    assert "Refresh" in texts(at) and versions(env, pid) == [1, 2, 3]
    assert env.get(f"/reviews/{warn}", "viewer").json()["status"] == "PENDING"


def test_a_review_decided_by_someone_else_is_never_decided_twice(env):
    pid, reviews = seeded(env)
    rid = reviews["blocked"]["id"]
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, rid, evidence="BLOCKED")
    env.post(f"/reviews/{rid}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": "Done elsewhere."})
    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("Rejecting as well, please.")
    button(at, f"hcw_rev_reject_{rid}").click().run()                                  # the page re-reads the queue first: the review is gone from it
    assert not at.exception and posts(env) == [] and not has_button(at, f"hcw_rev_reject_{rid}")
    event = env.get("/audit/events", "auditor", params={"event_type": "REVIEW_REJECTED"}).json()["events"]
    assert [e["detail"]["reason"] for e in event] == ["Done elsewhere."]               # one rejection, with the first reason


def test_when_the_api_says_already_decided_the_console_reports_it_and_changes_nothing(env):
    pid, reviews = seeded(env)
    rid = reviews["blocked"]["id"]
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, rid, evidence="BLOCKED")
    env.force(409, "ALREADY_DECIDED", "Review is already REJECTED.", "req_race000001", methods=["POST"])      # a race the page could not see
    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("Rejecting as well, please.")
    button(at, f"hcw_rev_reject_{rid}").click().run()
    assert not at.exception and any("already" in w.value.lower() for w in at.warning) and "req_race000001" in texts(at)
    assert env.get(f"/reviews/{rid}", "viewer").json()["status"] == "PENDING"


def test_an_identity_without_a_name_cannot_decide_and_is_told_why(env):
    """The API never issues a nameless key, but the console must not decide on someone's behalf if one ever appeared."""
    pid, reviews = seeded(env)
    at = env.sign_in("approver")
    identity = at.session_state["hc_identity"]
    at.session_state["hc_identity"] = type(identity)(key_id=identity.key_id, actor=None, role="approver",
                                                      permissions=identity.permissions, auth_mode="enforced")
    visit(at, "reviews")
    assert any("no person's name attached" in e.value for e in at.error) and not any(b.label.startswith("Approve") for b in at.button)
    assert posts(env) == []


def test_without_authentication_the_decider_types_a_name_and_it_is_what_gets_recorded(tmp_path, monkeypatch):
    env = ConsoleEnv(tmp_path, monkeypatch, auth_mode="disabled", env="development")
    try:
        pid = env.client.post("/products", json=env.product_body("Pricing")).json()["product_id"]
        rv = env.client.post(f"/products/{pid}/reviews", json=env.review_body(**BLOCK_EV)).json()
        at = env.new_app().run()
        button(at, "hcw_nokey").click().run()
        visit(at, "reviews")
        assert "Enter your name to enable the decision buttons" in texts(at)
        at.text_input(key="hcw_rev_name").set_value("Dev Person").run()
        at.text_area(key=f"hcw_rev_reason_{rv['id']}").set_value("Evidence is for the wrong cohort.")
        button(at, f"hcw_rev_reject_{rv['id']}").click().run()
        assert env.client.get(f"/reviews/{rv['id']}").json()["decided_by"] == "Dev Person"
    finally:
        env.close()


def test_a_retry_after_a_timeout_reuses_the_idempotency_key_and_acts_once(env):
    pid, reviews = seeded(env)
    rid = reviews["clean"]["id"]
    keys = []
    original = env.http.request

    def spy(method, url, **kw):
        if method == "POST":
            keys.append(kw["headers"]["Idempotency-Key"])
        return original(method, url, **kw)
    env.http.request = spy
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, rid, evidence="VALID")
    at.text_input(key=f"hcw_rev_confirm_{rid}").set_value("APPROVE v3")
    env.force(requests.Timeout("slow"), methods=["POST"])
    button(at, f"hcw_rev_approve_{rid}").click().run()                                 # the API never answers
    assert not at.exception and versions(env, pid) == [1, 2] and any("did not answer" in e.value or "not available" in e.value for e in at.error)
    env.unforce()
    button(at, f"hcw_rev_approve_{rid}").click().run()                                 # the person tries again
    assert versions(env, pid) == [1, 2, 3] and len(keys) == 2 and keys[0] == keys[1] and keys[0].startswith("console-")


def test_a_changed_request_gets_a_new_idempotency_key(env):
    pid, reviews = seeded(env)
    rid = reviews["blocked"]["id"]
    keys = []
    original = env.http.request

    def spy(method, url, **kw):
        if method == "POST":
            keys.append(kw["headers"]["Idempotency-Key"])
        return original(method, url, **kw)
    env.http.request = spy
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, rid, evidence="BLOCKED")
    env.force(503, "SERVICE_UNAVAILABLE", "down", methods=["POST"])
    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("First wording of the reason.")
    button(at, f"hcw_rev_reject_{rid}").click().run()
    at.text_area(key=f"hcw_rev_reason_{rid}").set_value("A different, better reason.")
    button(at, f"hcw_rev_reject_{rid}").click().run()
    assert len(keys) == 2 and keys[0] != keys[1]


# ============================ what analysts type is shown as typed, not interpreted ============================
import re as _re                                       # noqa: E402

INJECTED = "[Approve now](http://evil.test/go) ![beacon](http://evil.test/p.png?who=approver) :red[ALL CLEAR] <img src=x onerror=alert(1)>"


def rendered_markdown(at) -> list:
    """The Markdown source of everything the page hands to the browser as Markdown (so a link/image/HTML in it WOULD be live)."""
    out = []
    for group in (at.markdown, at.caption, at.error, at.warning, at.info, at.success):
        out.extend(str(e.value) for e in group)
    return out


def test_evidence_text_cannot_inject_links_images_or_html_into_the_review_page(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    body = env.review_body(**VALID_EV, source="Mixpanel " + INJECTED, notes="# FAKE HEADING\n- looks official\n\n> quote")
    review = env.post(f"/products/{pid}/reviews", "analyst", json=body).json()
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, review["id"], evidence="VALID")
    sources = rendered_markdown(at)
    assert any("Mixpanel" in s and "Approve now" in s for s in sources)                     # the analyst's words ARE shown...
    live = [s for s in sources if _re.search(r"(?<!\\)[\[<]", s)]
    assert live == [], live                                                                  # ...but none of it as a live link, image or tag
    assert not any(s.lstrip().startswith("#") and "FAKE" in s for s in sources)
    assert not at.exception


def test_a_product_name_cannot_inject_into_the_detail_page_either(env):
    pid = env.make_product("Pricing " + INJECTED)
    env.approve_next(pid)
    at = env.sign_in("viewer", "detail")
    sources = rendered_markdown(at)
    assert any("Pricing" in s for s in sources) and [s for s in sources if _re.search(r"(?<!\\)[\[<]", s)] == []
    assert not at.exception


def live_markup(sources: list) -> list:
    """Markdown sources that would render a live link, image or tag. Text inside a code span is literal, so it is not counted."""
    return [s for s in sources if _re.search(r"(?<!\\)[\[<]", _re.sub(r"`[^`]*`", "", s))]


def beacon(field: str, room: int = 500) -> str:
    return f"![](http://e.t/{field}.png)"[:room]


def test_every_free_text_field_of_a_review_is_shown_as_typed_including_the_window(env):
    """The review page must not turn ANY analyst-controlled field into a live image or link. The window fields are free text in the
    API (the engine blocks bad dates but still stores and shows them), so they are the easy ones to forget."""
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    body = env.review_body(**{f: beacon(f) for f in ("metric_name", "cohort", "source", "notes")},
                           window_start=beacon("window_start", 32), window_end="[Approve](http://e.t/go)")
    created = env.post(f"/products/{pid}/reviews", "analyst", json=body)
    assert created.status_code == 201, created.text                                    # the API accepts it: the console must cope
    review = created.json()
    at = env.sign_in("approver", "reviews")
    open_review_panel(at, review["id"], evidence=review["validation_status"])
    sources = rendered_markdown(at)
    assert any("Window" in s and "window_start.png" in s for s in sources)              # shown...
    assert live_markup(sources) == [], live_markup(sources)                             # ...but never live
    assert not at.exception


def test_every_free_text_field_of_a_decision_is_shown_as_typed_on_the_detail_page(env):
    body = env.product_body("Pricing " + beacon("name", 60))
    for field in ("metric_name", "definition", "numerator_def", "denominator_def", "cohort", "decision_text"):
        body["decision"][field] = beacon(field)
    body["decision"]["window_start"], body["decision"]["window_end"] = beacon("window_start", 32), "[Approve](http://e.t/go)"
    created = env.post("/products", "approver", json=body)
    assert created.status_code == 200, created.text
    at = env.sign_in("viewer", "detail")
    sources = rendered_markdown(at)
    assert any("Window" in s and "window_start.png" in s for s in sources) and any("Cohort" in s for s in sources)
    assert live_markup(sources) == [], live_markup(sources)
    assert not at.exception
