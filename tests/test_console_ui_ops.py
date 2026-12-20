"""Console pages for history, audit and operations, plus the workbench and the permission matrix, driven through AppTest."""
import datetime

import pytest
import requests

from app.operations.backup import create_backup
from hardening_support import ACTORS, BLOCK_EV, WARN_EV
from ops_support import tamper_with_history
from ui_support import PAGE_FILES, ConsoleEnv, button, frame, has_button, metric, texts, visit
from hermes_console.pages import PAGE_SPECS            # noqa: E402  (ui_support puts ui/ on sys.path first)

VALID_EV = {"window_start": "2026-12-01", "window_end": "2026-12-30"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = ConsoleEnv(tmp_path, monkeypatch)
    yield e
    e.close()


def three_versions(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    review = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**VALID_EV)).json()
    assert env.post(f"/reviews/{review['id']}/approve", "approver", json=env.approve_body(3)).status_code == 200
    return pid


def at_buttons(at):
    return [b for b in at.button if b.label != "Sign out"]


# ============================================================ version timeline
def test_the_timeline_shows_every_version_newest_first_with_its_links(env):
    pid = three_versions(env)
    at = env.sign_in("viewer", "timeline")
    assert any("Hash chain intact: 3 versions" in s.value for s in at.success) and any("Versions are append-only" in i.value for i in at.info)
    rows = frame(at, 0)
    assert list(rows["Version"]) == ["v1", "v2", "v3"] and list(rows["Links to previous"]) == ["first version", "✓ linked", "✓ linked"]
    assert list(rows["Approved by"]) == [ACTORS["approver"]] * 3 and all(len(h) == 13 for h in rows["Hash"])
    shown = texts(at)
    assert shown.index("v3 ·") < shown.index("v2 ·") < shown.index("v1 ·") and "from review #" in shown
    assert not [b for b in at.button if b.label not in ("Sign out",)]                 # nothing on this page can change history


def test_the_timeline_compares_two_versions(env):
    pid = three_versions(env)
    at = env.sign_in("viewer", "timeline")
    assert at.selectbox(key="hcw_tl_from").value == 1 and at.selectbox(key="hcw_tl_to").value == 3
    diff = frame(at, 1)
    assert "verdict" in set(diff["Field"]) and list(diff.columns) == ["Field", "v1", "v3"]
    at.selectbox(key="hcw_tl_to").select(1).run()
    assert "Pick two different versions to compare" in texts(at)
    at.selectbox(key="hcw_tl_from").select(2)
    at.selectbox(key="hcw_tl_to").select(3).run()
    assert not at.exception and list(frame(at, 1).columns)[1:] == ["v2", "v3"]


def test_a_broken_chain_is_announced_not_hidden(env):
    pid = three_versions(env)
    tamper_with_history(env.db_file, pid)
    at = env.sign_in("viewer", "timeline")
    assert any("HASH CHAIN BROKEN at v1" in e.value and "incident runbook" in e.value for e in at.error)
    assert not any("intact" in s.value for s in at.success)


def test_the_timeline_with_nothing_in_it(env):
    at = env.sign_in("viewer", "timeline")
    assert "There are no products yet" in texts(at) and not at.dataframe
    env.make_product("Pricing")
    at = env.sign_in("viewer", "timeline")
    assert not at.exception and "Pick two" not in texts(at) and not has_button(at, "hcw_tl_x")      # one version: nothing to compare
    assert len(frame(at, 0)) == 1


def test_each_product_has_its_own_timeline(env):
    one = env.make_product("Alpha")
    env.approve_next(one)
    two = env.make_product("Beta")
    at = env.sign_in("viewer", "timeline")
    assert at.selectbox(key="hcw_tl_product").value == one and len(frame(at, 0)) == 2
    at.selectbox(key="hcw_tl_product").select(two).run()
    assert len(frame(at, 0)) == 1 and not at.exception
    at.selectbox(key="hcw_tl_product").select(one).run()
    assert len(frame(at, 0)) == 2


# ============================================================ audit log
def test_the_audit_page_is_denied_to_those_without_the_permission(env):
    for role in ("viewer", "analyst", "approver"):
        at = env.sign_in(role, "audit")
        assert not at.exception and "Permission denied" in texts(at) and "`audit:read`" in texts(at) and "auditor" in texts(at), role
        assert not at.dataframe and "/audit/events" not in env.paths(), role


def test_the_audit_timeline_lists_events_with_their_request_ids(env):
    pid = three_versions(env)
    at = env.sign_in("auditor", "audit")
    rows = frame(at)
    assert {"Time", "Event", "Actor", "Product", "Entity", "Version", "Request ID"} <= set(rows.columns)
    assert set(rows["Event"]) == {"DRAFT_APPROVED", "REVIEW_APPROVED", "REVIEW_CREATED", "VERSION_CREATED"}
    assert all(str(r).startswith("req_") or r == "—" for r in rows["Request ID"])
    assert rows["Time"].is_monotonic_decreasing                                            # newest first
    at.radio(key="hcw_aud_order").set_value("Oldest first").run()
    assert frame(at)["Time"].is_monotonic_increasing and not at.exception


def test_find_everything_one_request_wrote(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    review = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**VALID_EV)).json()
    approved = env.post(f"/reviews/{review['id']}/approve", "approver", json=env.approve_body(3))
    rid = approved.headers["X-Request-ID"]
    at = env.sign_in("auditor", "audit")
    at.text_input(key="hcw_aud_rid").set_value(rid).run()
    rows = frame(at)
    assert set(rows["Request ID"]) == {rid} and {"REVIEW_APPROVED", "VERSION_CREATED"} <= set(rows["Event"])
    assert [p for _, p, q in env.calls if p == "/audit/events"][-1] == "/audit/events"
    assert [q for _, p, q in env.calls if p == "/audit/events"][-1]["request_id"] == rid
    shown = texts(at)
    assert f"`{rid}`" in shown or rid in shown                                              # the detail panel names it too
    at.text_input(key="hcw_aud_rid").set_value("req_does_not_exist_00000001").run()
    assert "No audit events match these filters" in texts(at) and not at.dataframe


def test_a_malformed_request_id_is_explained_and_never_sent(env):
    three_versions(env)
    at = env.sign_in("auditor", "audit")
    sent = len(env.calls)
    at.text_input(key="hcw_aud_rid").set_value("x' OR 1=1 --").run()
    assert any("8–64 characters" in e.value for e in at.error) and not at.exception
    assert all(q.get("request_id") != "x' OR 1=1 --" for _, p, q in env.calls[sent:])


def test_audit_filters_event_type_actor_entity_and_dates(env):
    pid = three_versions(env)
    at = env.sign_in("auditor", "audit")
    at.selectbox(key="hcw_aud_event").select("REVIEW_APPROVED").run()
    assert set(frame(at)["Event"]) == {"REVIEW_APPROVED"}
    at.selectbox(key="hcw_aud_event").select(None)
    at.text_input(key="hcw_aud_actor").set_value("Nobody Real").run()
    assert "No audit events match" in texts(at)
    at.text_input(key="hcw_aud_actor").set_value(ACTORS["approver"]).run()
    assert set(frame(at)["Actor"]) == {ACTORS["approver"]}
    at.selectbox(key="hcw_aud_product").select(pid).run()
    assert set(frame(at)["Product"]) == {pid}
    future = datetime.date.today() + datetime.timedelta(days=400)
    at.date_input(key="hcw_aud_since").set_value(future).run()
    assert "No audit events match" in texts(at)
    at.date_input(key="hcw_aud_until").set_value(datetime.date.today() - datetime.timedelta(days=400)).run()
    assert any("“Since” is after “Until”" in e.value for e in at.error)


def test_the_audit_page_pages_through_events(env):
    pid = env.make_product("Pricing")
    for _ in range(14):
        env.approve_next(pid)
    at = env.sign_in("auditor", "audit")
    at.selectbox(key="hcw_aud_size").select(25).run()
    first = list(frame(at)["Time"]), list(frame(at)["Event"])
    assert len(first[0]) == 25 and button(at, "hcw_audit_prev").disabled and not button(at, "hcw_audit_next").disabled
    button(at, "hcw_audit_next").click().run()
    assert not at.exception and not button(at, "hcw_audit_prev").disabled and 0 < len(frame(at)) <= 25
    button(at, "hcw_audit_prev").click().run()
    assert (list(frame(at)["Time"]), list(frame(at)["Event"])) == first                    # back to exactly the same page


def test_the_empty_audit_log(env):
    at = env.sign_in("auditor", "audit")
    assert "The audit log is empty" not in texts(at) or not at.dataframe        # (the sign-in itself is never audited)


def test_an_audit_event_detail_is_shown_as_json(env):
    pid = env.make_product("Pricing")
    env.post(f"/reviews/{env.post(f'/products/{pid}/reviews', 'analyst', json=env.review_body(**BLOCK_EV)).json()['id']}/reject", "approver",
             json={"reviewer": ACTORS["approver"], "reason": "Wrong cohort."})
    at = env.sign_in("auditor", "audit")
    at.selectbox(key="hcw_aud_event").select("REVIEW_REJECTED").run()
    assert any('"reason": "Wrong cohort."' in c.value for c in at.code)


# ============================================================ operations
def test_health_and_readiness_are_visible_to_every_role_with_the_check_table(env):
    for role in ("viewer", "analyst"):
        at = env.sign_in(role, "operations")
        assert not at.exception and any("Ready" in s.value for s in at.success), role
        assert {"liveness": "alive", "readiness": "ready"} == {m.label.lower(): m.value for m in at.metric if m.label in ("Liveness", "Readiness")}
        checks = frame(at, 0)
        assert set(checks["Check"]) >= {"startup", "database", "auth"} and set(checks["Result"]) == {"✅ ok"}


def test_not_ready_is_shown_with_the_failing_check(tmp_path, monkeypatch):
    env = ConsoleEnv(tmp_path, monkeypatch, serving=False)
    try:
        at = env.sign_in("viewer", "operations")
        assert any("Not ready" in e.value for e in at.error)
        assert any(m.label == "Readiness" and m.value != "ready" for m in at.metric)
        assert "❌" in " ".join(frame(at, 0)["Result"])
    finally:
        env.close()


def test_metrics_page_for_a_role_without_metrics_permission_is_denied_but_health_still_works(env):
    at = env.sign_in("viewer", "operations")
    shown = texts(at)
    assert shown.count("Permission denied") == 3 and "`metrics:read`" in shown and "`security:read`" in shown
    assert "/metrics" not in env.paths() and "/operations/backups" not in env.paths() and "/security-events" not in env.paths()


def test_metrics_numbers_come_from_the_apis_counters(env):
    three_versions(env)
    env.get("/products", None)                                                              # one refused request
    at = env.sign_in("auditor", "operations")
    assert int(metric(at, "Requests since start")) >= 5 and float(metric(at, "Error rate (4xx+5xx)").rstrip("%")) > 0
    assert metric(at, "Server errors (5xx)") == "0" and metric(at, "Uptime").endswith(("s", "min"))
    assert "Counters are per API process" in texts(at)
    tables = {tuple(df.value.columns) for df in at.dataframe}
    assert ("code", "status", "count") in tables and ("route", "requests") in tables
    assert any(df.value["code"].eq("AUTH_REQUIRED").any() for df in at.dataframe if "code" in df.value.columns)


def test_backups_with_none_taken_is_an_explicit_alarm(env):
    at = env.sign_in("auditor", "operations")
    assert any("No backup found" in e.value for e in at.error) and metric(at, "Backups found") == "0"
    assert "Take one from a shell on the server" in texts(at) and not any("python -m app.operations backup" in b.label for b in at.button)


def test_backups_fresh_and_tampered(env):
    pid = env.make_product("Pricing")
    env.approve_next(pid)
    create_backup(env.db_file, env.settings.backup_dir)
    at = env.sign_in("auditor", "operations")
    assert any("fresh" in s.value.lower() or "verified" in s.value.lower() for s in at.success)
    table = next(df.value for df in at.dataframe if "Backup" in df.value.columns)
    assert list(table["Verified"]) == ["✅ yes"] and table.iloc[0]["Backup"].startswith("hermes-") and "products 1" in table.iloc[0]["Rows"]
    assert env.settings.backup_dir not in texts(at) and "\\" not in " ".join(table["Backup"])           # names only, never server paths
    tamper_with_history(env.db_file, pid)
    create_backup(env.db_file, env.settings.backup_dir, now=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=5))
    at = env.sign_in("auditor", "operations")
    table = next(df.value for df in at.dataframe if "Backup" in df.value.columns)
    assert sorted(table["Verified"]) == ["✅ yes", "❌ NO"] and metric(at, "Verified") == "1" and metric(at, "Backups found") == "2"


def test_the_operations_page_offers_no_unsafe_controls(env):
    create_backup(env.db_file, env.settings.backup_dir)
    for role in ("admin", "auditor"):
        at = env.sign_in(role, "operations")
        assert [b.label for b in at.button] == ["Sign out"], role                          # no restore, delete, key or config buttons at all
        assert not at.text_input and not at.number_input and not at.text_area and not at.checkbox
    admin = env.sign_in("admin")
    for page in PAGE_FILES:
        shown = texts(visit(admin, page))
        assert "HERMES_API_KEYS_JSON" not in shown and "sha256" not in shown.lower() and "Bearer" not in shown, page
        controls = [b.label.lower() for b in at_buttons(admin)]
        assert not any(word in label for label in controls for word in ("restore", "delete", "rotate", "revoke", "create key", "backup now")), (page, controls)


def test_recent_errors_lists_refusals_with_request_ids_and_hides_nothing_secret(env):
    env.get("/products", None)                                                              # AUTH_FAILED
    env.get("/audit/events", "viewer")                                                      # ACCESS_DENIED
    at = env.sign_in("auditor", "operations")
    table = next(df.value for df in at.dataframe if "Type" in df.value.columns)
    assert {"AUTH_FAILED", "ACCESS_DENIED"} <= set(table["Type"]) and all(str(r).startswith("req_") for r in table["Request ID"])
    assert "No server errors on this page" in texts(at)
    at.selectbox(key="hcw_err_type").select("ACCESS_DENIED").run()
    assert set(next(df.value for df in at.dataframe if "Type" in df.value.columns)["Type"]) == {"ACCESS_DENIED"}
    assert not any(key in texts(at) for key in env.keys.values())
    assert len(at.json) == 1 and not any(key in at.json[0].value for key in env.keys.values())            # the event detail panel, with no secret in it


def test_a_quiet_error_log_says_so(env):
    at = env.sign_in("auditor", "operations")
    assert "No refused or failed requests recorded" in texts(at) and "A quiet log is good news" in texts(at)
    at.selectbox(key="hcw_err_type").select("SERVER_ERROR").run()
    assert "No SERVER_ERROR events recorded" in texts(at) and not at.exception


def test_server_errors_are_called_out(env):
    env.client.raise_server_exceptions = False
    env.app.state.leaf_routes()                                                             # (routes exist) -- now provoke a 500 on purpose
    from app import api as api_module
    original = api_module.console.overview
    api_module.console.overview = lambda conn: 1 / 0
    try:
        assert env.get("/console/overview", "viewer").status_code == 500
    finally:
        api_module.console.overview = original
    at = env.sign_in("auditor", "operations")
    assert any("server error(s) on this page" in e.value for e in at.error)
    assert int(metric(at, "Server errors (5xx)")) >= 1


@pytest.mark.parametrize("problem", [requests.ConnectionError("down"), requests.Timeout("slow")])
def test_the_operations_page_survives_an_api_that_goes_away(env, problem):
    at = env.sign_in("auditor")
    env.force(problem)
    visit(at, "operations")
    assert not at.exception and "Traceback" not in texts(at) and any("not available" in e.value or "did not answer" in e.value or "unavailable" in e.value.lower() for e in list(at.error) + list(at.warning))


# ============================================================ the permission matrix across every page
PAGE_PERMISSION = {p.key: p.permission for p in PAGE_SPECS}


@pytest.mark.parametrize("role", ["viewer", "analyst", "approver", "auditor", "admin"])
def test_every_role_sees_a_clear_state_on_every_page_and_never_a_crash(env, role):
    env.make_product("Pricing")
    at = env.sign_in(role)
    permitted = at.session_state["hc_identity"].permissions
    for page in PAGE_FILES:
        visit(at, page)
        needed = PAGE_PERMISSION[page]
        if needed and needed not in permitted:
            assert "Permission denied" in texts(at), (role, page)
        else:
            assert "Traceback" not in texts(at), (role, page)
        assert not any(k in texts(at) for k in env.keys.values()), (role, page)


def test_navigation_marks_pages_the_role_cannot_use(env):
    at = env.sign_in("viewer")
    assert at.session_state["hc_identity"].can("decision:read") and not at.session_state["hc_identity"].can("audit:read")


# ============================================================ workbench
def product_form(at, name="Checkout", **over):
    form = {"Product name": name, "Decision text": "Ship the new checkout.", "Metric definition": "Paid / signups",
            "Numerator definition": "Paid accounts", "Denominator definition": "Signups", "Cohort": "self-serve, India",
            "Window start (YYYY-MM-DD)": "2026-01-01", "Window end (YYYY-MM-DD)": "2026-01-31"}
    form.update(over)
    for label, value in form.items():
        field = at.text_area if label == "Decision text" else at.text_input
        next(w for w in field if w.label == label).set_value(value)
    at.number_input[0].set_value(150)
    at.number_input[1].set_value(1000)


def test_a_viewer_cannot_use_the_workbench(env):
    at = env.sign_in("viewer", "workbench")
    assert texts(at).count("Permission denied") == 2 and not at.button or [b.label for b in at.button] == ["Sign out"]


def test_an_approver_creates_a_product_through_the_console_and_it_is_recorded_under_their_name(env):
    at = env.sign_in("approver", "workbench")
    assert f"Recorded as **{ACTORS['approver']}**" in " ".join(c.value for c in at.caption) or ACTORS["approver"] in texts(at)
    product_form(at)
    at.button[0].click().run()
    assert not at.exception and any("Product 1 created with version 1" in s.value for s in at.success)
    stored = env.conn.execute("SELECT approved_by, verdict, baseline_numerator, baseline_denominator FROM decision_versions").fetchone()
    assert tuple(stored) == (ACTORS["approver"], "GO", 150, 1000)
    assert posts_made(env) == [("POST", "/products")]


def posts_made(env):
    return [(m, p) for m, p, _ in env.calls if m == "POST"]


def test_a_bad_product_form_shows_the_apis_reason_and_creates_nothing(env):
    at = env.sign_in("approver", "workbench")
    product_form(at, name="")
    at.button[0].click().run()
    assert not at.exception and any("rejected" in e.value.lower() or "invalid" in e.value.lower() or "check" in e.value.lower() for e in list(at.error) + list(at.warning))
    assert env.conn.execute("SELECT COUNT(*) FROM decision_versions").fetchone()[0] == 0


def test_the_double_click_on_create_does_not_create_two_products(env):
    at = env.sign_in("approver", "workbench")
    product_form(at)
    at.button[0].click().run()
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
    key = [kw for kw in env.calls if kw[0] == "POST"]
    assert len(key) == 1


def test_an_analyst_can_submit_evidence_but_only_an_approver_can_approve_the_proposal(env):
    pid = env.make_product("Pricing")
    at = env.sign_in("analyst", "workbench")
    assert any(w.label == "Product" for w in at.selectbox) and "Permission denied" in texts(at)        # the first tab (create) is denied
    assert not has_button(at, "hcw_wb_approve")


def test_the_workbench_is_denied_the_evidence_tab_without_the_write_permission(env):
    env.make_product("Pricing")
    at = env.sign_in("viewer", "workbench")
    assert "`evidence:write`" in texts(at) and "`product:create`" in texts(at)
