"""The operations documentation must describe the code that exists: every setting, metric, event, command and error
message it names is real, and everything real is named. A doc that drifts from the code is worse than none."""
import argparse
import re
from pathlib import Path

import pytest

from app.hardening.settings import LOG_FORMATS, LOG_LEVELS, STARTUP_CHECK_MODES, Settings
from app.operations import cli
from app.operations.metrics import CATALOG

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
OPERATIONS = (DOCS / "OPERATIONS.md").read_text(encoding="utf-8")
RUNBOOK = (DOCS / "RUNBOOK.md").read_text(encoding="utf-8")
INCIDENT = (DOCS / "INCIDENT_RESPONSE.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")


def source_files():
    for folder in ("app", "ui"):
        yield from (ROOT / folder).rglob("*.py")


def code_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in source_files())


# ======================= settings =======================
def env_vars_in_code() -> set:
    return set(re.findall(r"\bHERMES_[A-Z][A-Z0-9_]*\b", code_text()))


def documented_settings() -> dict:
    """{variable: default cell} from the first two columns of the tables in OPERATIONS.md section 1."""
    rows = {}
    for line in OPERATIONS.split("## 2. Running the server")[0].splitlines():
        m = re.match(r"^\| `(HERMES_[A-Z0-9_]+)` \| ([^|]*) \|", line)
        if m:
            rows[m.group(1)] = m.group(2).strip()
    return rows


def test_every_setting_the_code_reads_is_documented_in_operations_md_and_in_env_example():
    code = env_vars_in_code()
    assert code, "found no HERMES_ variables in the source: the regex is wrong"
    docs, example = set(documented_settings()), set(re.findall(r"\bHERMES_[A-Z][A-Z0-9_]*\b", ENV_EXAMPLE))
    assert code - docs == set(), f"read by the code but missing from docs/OPERATIONS.md section 1: {sorted(code - docs)}"
    assert code - example == set(), f"read by the code but missing from .env.example: {sorted(code - example)}"


def test_operations_md_does_not_document_a_setting_that_no_longer_exists():
    assert set(documented_settings()) - env_vars_in_code() == set()


DEFAULT_ATTRS = {
    "HERMES_ENV": "env", "HERMES_AUTH_MODE": "auth_mode", "HERMES_RATE_LIMIT_PER_MINUTE": "rate_limit_per_minute",
    "HERMES_RATE_LIMIT_WRITES_PER_MINUTE": "rate_limit_writes_per_minute",
    "HERMES_AUTH_FAIL_LIMIT_PER_MINUTE": "auth_fail_limit_per_minute", "HERMES_MAX_BODY_BYTES": "max_body_bytes",
    "HERMES_PROBE_LIMIT_PER_MINUTE": "probe_limit_per_minute",
    "HERMES_REQUIRE_IDEMPOTENCY_KEY": "require_idempotency_key", "HERMES_IDEMPOTENCY_TTL_SECONDS": "idempotency_ttl_seconds",
    "HERMES_IDEMPOTENCY_LOCK_SECONDS": "idempotency_lock_seconds", "HERMES_DB_PATH": "db_path",
    "HERMES_LOG_FORMAT": "log_format", "HERMES_LOG_LEVEL": "log_level", "HERMES_STARTUP_CHECKS": "startup_checks",
    "HERMES_AUTO_MIGRATE": "auto_migrate", "HERMES_SHUTDOWN_GRACE_SECONDS": "shutdown_grace_seconds",
    "HERMES_BACKUP_DIR": "backup_dir",
}


@pytest.mark.parametrize("variable, attribute", sorted(DEFAULT_ATTRS.items()))
def test_the_default_in_the_docs_is_the_default_in_the_code(variable, attribute):
    cell = documented_settings()[variable]
    actual = getattr(Settings.from_env({}), attribute)
    shown = str(actual).lower() if isinstance(actual, bool) else str(actual)
    assert cell == f"`{shown}`", f"{variable}: docs say {cell}, code says {shown!r}"


def test_the_docs_list_every_allowed_value_of_the_enumerated_settings():
    for value in (*LOG_FORMATS, *LOG_LEVELS, *STARTUP_CHECK_MODES):
        assert re.search(rf"`{value}`", OPERATIONS), f"OPERATIONS.md never mentions the allowed value `{value}`"


def test_the_shutdown_grace_range_in_the_docs_is_the_range_the_code_enforces():
    from app.hardening.settings import ConfigError
    assert Settings.from_env({"HERMES_ENV": "development", "HERMES_SHUTDOWN_GRACE_SECONDS": "300"}).validate()
    with pytest.raises(ConfigError):
        Settings.from_env({"HERMES_ENV": "development", "HERMES_SHUTDOWN_GRACE_SECONDS": "301"}).validate()
    assert "| 0 to 300 |" in OPERATIONS


def test_the_audit_query_limits_in_the_docs_are_the_limits_in_the_code():
    from app.operations.auditquery import DEFAULT_LIMIT, MAX_LIMIT
    assert (DEFAULT_LIMIT, MAX_LIMIT) == (50, 200)
    assert "| `limit` | 1-200, default 50 |" in OPERATIONS


# ======================= metrics =======================
def test_every_metric_is_documented_with_its_type_and_labels():
    for name, spec in CATALOG.items():
        row = next((ln for ln in OPERATIONS.splitlines() if ln.startswith(f"| `{name}` |")), None)
        assert row, f"{name} is not in the metrics table of OPERATIONS.md"
        assert f"| {spec.kind} |" in row, f"{name}: the docs give a different type than {spec.kind}"
        for label in spec.labels:
            assert f"`{label}`" in row, f"{name}: label {label} is not documented"


def test_operations_md_does_not_document_a_metric_that_does_not_exist():
    named = set(re.findall(r"\bhermes_[a-z_]+\b", OPERATIONS))
    known = set(CATALOG)
    stripped = {re.sub(r"_(bucket|sum|count)$", "", n) for n in named}
    assert stripped - known == set(), f"documented but not in CATALOG: {sorted(stripped - known)}"


# ======================= endpoints, commands, events =======================
@pytest.mark.parametrize("path", ["/health/live", "/health/ready", "/metrics", "/audit/events"])
def test_every_new_endpoint_is_documented(path):
    assert path in OPERATIONS and path in README


def cli_commands() -> list:
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return sorted(sub.choices)


def test_every_cli_command_is_documented_in_the_operations_guide_and_the_cli_docstring():
    commands = cli_commands()
    assert commands == ["backup", "check", "check-config", "list-backups", "migrate", "restore", "restore-drill", "serve", "verify-backup"]
    for command in commands:
        assert f"python -m app.operations {command}" in OPERATIONS or f"... {command}" in OPERATIONS, command
        assert re.search(rf"^\s+{re.escape(command)}\s", cli.__doc__, re.M), f"{command} is missing from the cli.py docstring"


def test_the_startup_complete_fields_and_db_states_in_the_docs_are_the_ones_the_code_reports():
    api = (ROOT / "app" / "api.py").read_text(encoding="utf-8")
    startup = (ROOT / "app" / "operations" / "startup.py").read_text(encoding="utf-8")
    for field in ("schema_version", "db_state", "integrity", "pre_migration_backup"):
        assert f"{field}=" in api.split('"startup_complete"', 1)[1].split("yield", 1)[0], field
    states = set(re.findall(r'report\["state"\] = "(\w+)"', startup)) | {"fresh"}
    assert states == {"fresh", "current", "migrated"}
    for state in states:
        assert f"`{state}`" in OPERATIONS.split("`startup_complete`", 1)[1].split("\n", 1)[0], state
        assert f'"db_state":"{state}"' in RUNBOOK, f"the runbook never shows what db_state {state} looks like in the log"


def test_the_exit_codes_in_the_docs_match_the_cli():
    assert (cli.EXIT_OK, cli.EXIT_FAILED, cli.EXIT_PROBLEM) == (0, 1, 3)
    line = next(ln for ln in OPERATIONS.splitlines() if ln.startswith("JSON on standard error") or "Exit codes:" in ln)
    for fragment in ("`0` ok", "`1` the operation failed", "`2` bad usage", "`3` it ran but found a problem"):
        assert fragment in OPERATIONS


def test_every_event_the_code_logs_is_in_the_documented_event_list():
    code = code_text()
    events = set(re.findall(r'"event":\s*"([a-z_]+)"', code)) | set(re.findall(r'log_event\(\s*[\w.]+,\s*[\w.]+,\s*"([a-z_]+)"', code))
    assert {"startup_complete", "drain_started", "shutdown_complete", "journal_recovered", "http_request"} <= events
    undocumented = [e for e in sorted(events) if f"`{e}`" not in OPERATIONS]
    assert undocumented == [], f"logged but not documented in OPERATIONS.md section 4: {undocumented}"


def test_the_access_log_fields_in_the_docs_are_the_fields_the_code_writes():
    middleware = (ROOT / "app" / "hardening" / "middleware.py").read_text(encoding="utf-8")
    block = middleware.split("fields = {", 1)[1].split("}\n", 1)[0]
    written = set(re.findall(r'"([a-z_]+)":', block)) | {"idempotent_replay"}
    section = OPERATIONS.split("### The access log", 1)[1].split("### Other events", 1)[0]
    documented = set(re.findall(r"`([a-z_]+)`", section))
    assert written <= documented, f"written to the access log but not documented: {sorted(written - documented)}"


# ======================= the incident guide quotes real messages =======================
@pytest.mark.parametrize("phrase", [
    "hash chain broken", "migration was interrupted", "cannot be read as SQLite", "failed its integrity checks",
    "no API keys are configured", "cannot read HERMES_API_KEYS_FILE", "supports up to", "unrecovered journal",
    "Refusing to migrate without a safety backup", "HERMES_AUTO_MIGRATE is false",
])
def test_every_message_the_guides_tell_an_operator_to_look_for_exists_in_the_code(phrase):
    assert phrase in code_text(), f"the code never says {phrase!r}"
    assert phrase in INCIDENT or phrase in RUNBOOK or phrase in OPERATIONS or phrase in README


def test_the_fields_the_incident_guide_filters_logs_by_exist():
    for field in ("principal", "actor", "request_id", "route", "status_code"):
        assert f'"{field}"' in (ROOT / "app" / "hardening" / "middleware.py").read_text(encoding="utf-8")


# ======================= links and anchors =======================
def slug(heading: str) -> str:
    text = re.sub(r"[`*_]", "", heading.strip().lower())
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"\s", "-", text)


def anchors(path: Path) -> set:
    out, in_code = set(), False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            in_code = not in_code
        if not in_code and re.match(r"^#{1,6} ", line):
            out.add(slug(line.lstrip("#")))
    return out


@pytest.mark.parametrize("doc", ["README.md", "docs/OPERATIONS.md", "docs/RUNBOOK.md", "docs/INCIDENT_RESPONSE.md", "docs/SECURITY.md",
                                 "docs/ARCHITECTURE.md", "docs/PRD.md", "docs/API_ERRORS.md", "docs/DEPLOYMENT.md", "docs/CONSOLE.md", "docs/CONFIDENTIALITY.md"])
def test_every_relative_link_and_anchor_in_the_docs_resolves(doc):
    path = ROOT / doc
    text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
    problems = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if re.match(r"^[a-z]+://", target) or target.startswith("mailto:"):
            continue
        file_part, _, anchor = target.partition("#")
        dest = (path.parent / file_part).resolve() if file_part else path
        if not dest.is_file():
            problems.append(f"{target}: no such file")
        elif anchor and anchor not in anchors(dest):
            problems.append(f"{target}: no heading '{anchor}' in {dest.name}")
    assert problems == [], problems


def test_the_runbook_section_numbers_the_other_docs_refer_to_exist():
    headings = re.findall(r"^## (\d+)\. (.+)$", RUNBOOK, re.M)
    names = {int(n): title for n, title in headings}
    assert names[1] == "First deployment" and names[5] == "Roll back" and names[7] == "Restore" and names[8] == "Keys"
    assert names[6] == "Backups" and names[9] == "Planned restart" and names[3] == "Verify a deployment"
    incident = {int(n): t for n, t in re.findall(r"^## (\d+)\. (.+)$", INCIDENT, re.M)}
    assert incident[4].startswith("Suspected key compromise") and incident[5].startswith("The hash chain")
    assert incident[6].startswith("Corrupt") and incident[7].startswith("After a crash") and incident[8].startswith("Errors")


# ---------------------------------------------------------------------------------- the production rules, and the role matrix
def _production_rule_rows() -> set:
    text = OPERATIONS.split("### 1a. The production rules", 1)[1].split("\n## 2.", 1)[0]
    return {(m.group(1), m.group(2)) for m in re.finditer(r"^\| (error|warning) \| `([A-Za-z_*]+)` \|", text, re.M)}


def test_every_production_rule_the_code_applies_is_listed_in_section_1a():
    from test_production_gate import RULES
    documented = _production_rule_rows()
    for label, _mutate, severity, variable in RULES:
        assert (severity, variable) in documented, f"the rule '{label}' ({severity} on {variable}) is not in OPERATIONS.md section 1a"


def test_section_1a_names_only_settings_the_code_knows():
    from app.hardening.production import KNOWN_VARIABLES
    for severity, variable in _production_rule_rows():
        assert variable in KNOWN_VARIABLES or variable in ("HERMES_*", "ANTHROPIC_API_KEY"), f"{variable} is not a setting Hermes reads"


def test_the_role_matrix_in_security_md_is_the_one_the_code_enforces():
    """The table people read to decide who gets which role must be the table the server enforces."""
    from app.hardening.policy import ROLE_PERMISSIONS, ROLES
    security = (Path(__file__).resolve().parent.parent / "docs" / "SECURITY.md").read_text(encoding="utf-8")
    section = security.split("## 4. Authorization", 1)[1].split("\n## 5.", 1)[0]
    rows = re.findall(r"^\| `([a-z]+:[a-z]+)`[^|]*\|((?:[^|]*\|){%d})\s*$" % len(ROLES), section, re.M)
    assert rows, "no permission rows were found in SECURITY.md section 4"
    documented = {permission: {role for role, cell in zip(ROLES, cells.split("|")[:len(ROLES)]) if "yes" in cell.lower()}
                  for permission, cells in rows}
    in_code = {}
    for role, permissions in ROLE_PERMISSIONS.items():
        for permission in permissions:
            in_code.setdefault(str(getattr(permission, "value", permission)), set()).add(role)
    assert documented == in_code, {p: (documented.get(p), in_code.get(p)) for p in set(documented) | set(in_code)
                                   if documented.get(p) != in_code.get(p)}
