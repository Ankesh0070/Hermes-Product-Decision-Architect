"""One definition of 'looks like a secret', used by every door (logs, events, errors, answers, model output).

Fake secrets are built at run time from pieces, so this file itself holds nothing that looks like a credential (the
repository hygiene check would rightly refuse it).
"""
import json

import pytest

from app.hardening import redaction
from app.operations.logs import redact

HPK = "hpk" + "_" + "CANARY" + "0" * 28
ANT = "sk-" + "ant-" + "api03-" + "Q" * 30
JWT = "eyJ" + "h" * 12 + "." + "p" * 14 + "." + "s" * 14
AWS = "AKIA" + "ABCDEFGH12345678"
GH = "ghp_" + "a1B2" * 10
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END " + "RSA PRIVATE KEY-----"
DSN_PG = "postgresql://svc:" + "hunter2hunter2" + "@db.internal:5432/hermes"
URL_CREDS = "https://admin:" + "s3cretpass" + "@reports.example.com/export"

SECRETS = {"hermes key": HPK, "anthropic key": ANT, "jwt": JWT, "aws key id": AWS, "github token": GH,
           "private key": PEM, "connection string": DSN_PG, "url credentials": URL_CREDS,
           "bearer token": "Bearer " + "abcd1234efgh5678ijkl9012"}


@pytest.mark.parametrize("name", sorted(SECRETS))
def test_every_secret_shape_is_removed_from_business_text_too(name):
    """`business_text=True` is what runs over evidence notes and model answers: only rules that cannot mangle prose."""
    secret = SECRETS[name]
    out = redaction.redact_secrets(f"note: see {secret} for details", business_text=True)
    probe = secret.split()[-1].split("@")[0].split("//")[-1] if name != "private key" else "MIIEowIBAAKCAQEA"
    assert probe not in out and "REDACTED" in out
    assert redaction.contains_secret(f"x {secret} y")


@pytest.mark.parametrize("text", [
    "the token bucket refilled; password policy ok", "Retention improved 3 points; the API key rotation reduced failed logins",
    "approve draft 12 for Approver One (v3)", "see https://analytics.example.com/q3 and https://app.example.com/reports?id=7",
    "Q3 cohort: EU, paid, 12000 users. Definition: cancelled / active at start of month.",
    "password reset volume dropped 7%; token expiry is 15 minutes"])
def test_ordinary_business_text_is_never_mangled(text):
    assert redaction.redact_secrets(text, business_text=True) == text
    assert redact(text) == text
    assert redaction.secret_kinds(text) == []


def test_loose_rules_run_only_where_a_false_positive_is_cheap():
    """`password=...` is redacted in a log line, not in an evidence note where it might be prose or a formula."""
    assert "hunter2hunter2" not in redact("login failed password=hunter2hunter2 for bob")
    assert redaction.redact_secrets("set password=hunter2hunter2", business_text=True) == "set password=hunter2hunter2"


def test_the_log_filter_and_the_shared_rules_agree():
    for secret in SECRETS.values():
        assert redact(f"x {secret} y") == redaction.redact_secrets(f"x {secret} y")


def test_internal_details_are_removed_from_an_error_text():
    text = ('Traceback (most recent call last):\n  File "C:\\srv\\hermes\\app\\service.py", line 90, in propose\n'
            "sqlite3.OperationalError: no such table: proposals; see /var/lib/hermes/hermes.db and HERMES_DB_PATH, "
            "http://127.0.0.1:8000/x, app.hardening.middleware, SELECT id FROM proposals WHERE 1")
    out = redaction.redact_internal(text)
    for leak in ("service.py", "/var/lib/hermes", "HERMES_DB_PATH", "127.0.0.1", "hardening.middleware", "FROM proposals", "OperationalError"):
        assert leak not in out, leak


def test_redact_obj_walks_nested_structures_and_cuts_a_deep_one():
    data = {"a": [{"b": f"key {HPK}"}], "n": 5, "t": ("x", ANT)}
    out = redaction.redact_obj(data)
    assert HPK not in json.dumps(out) and ANT not in json.dumps(out) and out["n"] == 5
    deep: object = "leaf " + HPK
    for _ in range(40):
        deep = {"d": deep}
    assert HPK not in json.dumps(redaction.redact_obj(deep))
    assert redaction.find_secrets_in_obj(data) == ["anthropic_key", "hermes_key"]


def test_a_security_event_never_stores_a_secret_in_its_path_or_detail():
    from app.hardening.opsstore import OpsStore
    ops = OpsStore(":memory:")
    ops.record_event(request_id="req_x", event_type="ROUTE_PROBE", error_code="ROUTE_PROBE", status=404, method="GET",
                     route="(unmatched)", path=f"/exports/{HPK}/x", principal_id="k1", role="viewer", client_ip="1.2.3.4",
                     detail={"note": f"saw {ANT}", "kinds": ["a"]})
    stored = json.dumps(ops.list_events())
    assert HPK not in stored and ANT not in stored and "REDACTED" in stored
