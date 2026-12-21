"""Tools, endpoints and queries: nothing a caller (or a model) writes is ever used as a tool, a file, a command or SQL.

Hermes has no model tools and no endpoint that takes a tool name, URL, file path, command or policy id. These tests keep it
that way: static checks over the source (a new dynamic query or file access fails until someone has looked at it) and
behavioural checks with hostile input.
"""
import ast
import copy
import json
import re
from pathlib import Path

import pytest

from app.hardening import toolguard
from hardening_support import Env
from conftest import EVIDENCE

ROOT = Path(__file__).resolve().parent.parent
APP = sorted((ROOT / "app").rglob("*.py"))
rel = lambda p: p.relative_to(ROOT).as_posix()     # noqa: E731

SQLI = ["'; DROP TABLE products; --", "' OR '1'='1", "1; DELETE FROM decision_versions", "\" OR 1=1 --",
        "%' UNION SELECT sha256 FROM keys --", "x') ; PRAGMA writable_schema=1; --"]


def parse(path):
    return ast.parse(path.read_text(encoding="utf-8"))


# ======================================================================================================== static
def test_the_app_never_starts_a_process_loads_code_or_evaluates_text():
    forbidden_imports = {"subprocess", "pickle", "marshal", "ctypes", "runpy", "pty", "shelve", "xmlrpc", "telnetlib"}
    bare_calls = {"eval", "exec", "compile", "__import__"}                         # re.compile is an attribute call: not these
    # os.kill is not listed: operations/lifecycle.py re-raises the signal it was given on its OWN process id, once, after
    # draining (the default behaviour a handler replaced). It has no argument a caller can influence.
    os_calls = {"system", "popen", "startfile", "execv", "execl", "spawnv", "spawnl", "fork"}
    problems = []
    for path in APP:
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Import):
                problems += [(rel(path), a.name) for a in node.names if a.name.split(".")[0] in forbidden_imports]
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in forbidden_imports:
                problems.append((rel(path), node.module))
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in bare_calls:
                    problems.append((rel(path), node.func.id))
                if (isinstance(node.func, ast.Attribute) and node.func.attr in os_calls
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"):
                    problems.append((rel(path), "os." + node.func.attr))
    assert problems == []


# Every query whose text is not a literal, reviewed: the parts that vary come from constants in the code, never from a
# request, and every value travels as a bound parameter. Adding to this list is a decision, so it is written down.
REVIEWED_DYNAMIC_SQL = {
    ("app/audit.py", "list_log"), ("app/audit.py", "reconcile"), ("app/console.py", "_group_counts"), ("app/console.py", "_scalar"),
    ("app/console.py", "list_decisions"), ("app/console.py", "list_review_queue"), ("app/db.py", "connect"), ("app/db.py", "_migrate"),
    ("app/decision_engine.py", "list_drafts"), ("app/hardening/opsstore.py", "_db"), ("app/hardening/opsstore.py", "list_events"),
    ("app/operations/auditquery.py", "query_events"), ("app/operations/integrity.py", "file_problems"),
    ("app/operations/integrity.py", "_reference"), ("app/operations/integrity.py", "shape_problems"),
    ("app/operations/integrity.py", "counts"), ("app/review.py", "list_reviews"), ("app/service.py", "_insert_version"),
}


def dynamic_sql():
    found = set()
    for path in APP:
        stack = []

        class Visit(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()
            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Call(self, node):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in ("execute", "executemany", "executescript") and node.args:
                    first = node.args[0]
                    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                        found.add((rel(path), stack[-1] if stack else "<module>"))
                self.generic_visit(node)
        Visit().visit(parse(path))
    return found


def test_a_query_built_from_text_exists_only_where_it_has_been_reviewed():
    assert dynamic_sql() == REVIEWED_DYNAMIC_SQL


def test_the_names_formatted_into_sql_are_literals_in_the_code_never_request_values():
    """console._group_counts and _scalar take table, column and statement text: every call passes a string literal."""
    tree = parse(ROOT / "app" / "console.py")
    sites = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("_group_counts", "_scalar"):
            wanted = node.args[1:3] if node.func.id == "_group_counts" else node.args[1:2]
            assert wanted and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in wanted), ast.unparse(node)
            sites += 1
    assert sites >= 6
    # audit.reconcile loops over a fixed tuple of (table, kind, label); service._insert_version builds its columns from the
    # keys of a dict the code itself fills in. Neither takes a name from a caller.
    reconcile = next(n for n in ast.walk(parse(ROOT / "app" / "audit.py")) if isinstance(n, ast.FunctionDef) and n.name == "reconcile")
    loops = [n for n in ast.walk(reconcile) if isinstance(n, ast.For) and isinstance(n.iter, ast.Tuple)]
    assert loops and all(isinstance(c, ast.Constant) for loop in loops for t in loop.iter.elts for c in t.elts)


FILE_OWNERS = {"app/agent.py", "app/db.py", "app/hardening/auth.py", "app/operations/backup.py", "app/operations/cli.py",
               "app/operations/startup.py"}


def test_only_the_modules_that_own_a_file_touch_the_file_system():
    touching = set()
    for path in APP:
        text = path.read_text(encoding="utf-8")
        if re.search(r"\bopen\(|\.read_text\(|\.read_bytes\(|\.write_text\(|\.write_bytes\(|os\.remove|\.unlink\(|shutil\.", text):
            touching.add(rel(path))
    assert touching == FILE_OWNERS
    for endpoint_module in ("app/api.py", "app/service.py", "app/console.py", "app/review.py", "app/decision_engine.py", "app/audit.py"):
        assert endpoint_module not in touching


def test_the_api_serves_no_files_and_has_no_debug_mode():
    text = "\n".join(p.read_text(encoding="utf-8") for p in APP)
    for needle in ("StaticFiles", "FileResponse", "send_file", "debug=True", "reload=True", "show_error_details", "traceback.print"):
        assert needle not in text, needle
    from app.api import app as module_app
    assert module_app.debug is False
    deploy = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "deploy").rglob("*") if p.is_file())
    assert "--reload" not in deploy and "--debug" not in deploy


# ======================================================================================================== the surface
def openapi():
    return Env().app.openapi()


NAMES = re.compile(r"^(path|file|filename|filepath|url|uri|endpoint|command|cmd|shell|tool|tool_name|function|sql|policy|policy_id|"
                   r"rule|rule_id|script|module|import|exec|host|address|redirect|callback|webhook|template|prompt|system_prompt)$")


def test_no_endpoint_accepts_a_path_url_command_tool_or_policy_name():
    spec = openapi()
    names = set()
    for path, ops in spec["paths"].items():
        for op in ops.values():
            names |= {p["name"] for p in op.get("parameters", [])}
    for schema in spec.get("components", {}).get("schemas", {}).values():
        names |= set(schema.get("properties", {}))
    assert sorted(n for n in names if NAMES.match(n)) == []


def test_every_word_a_caller_may_choose_comes_from_a_closed_set():
    env = Env()
    spec = env.app.openapi()
    checked = 0
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if method != "get":
                continue
            for p in op.get("parameters", []):
                schema = p.get("schema", {})
                options = schema.get("enum") or [o for part in schema.get("anyOf", []) for o in part.get("enum", [])]
                if p["in"] == "query" and options:
                    url = re.sub(r"\{[^}]+\}", "1", path)
                    r = env.get(url, "admin", params={p["name"]: "NOT-A-VALID-CHOICE"})
                    assert r.status_code == 422, (path, p["name"])
                    assert "NOT-A-VALID-CHOICE" not in r.text
                    checked += 1
    assert checked >= 4


def test_hostile_text_in_filters_and_fields_is_only_ever_data():
    env = Env()
    pid = env.make_product()
    spec = env.app.openapi()
    before = {t: env.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("products", "decision_versions", "evidence")}
    for payload in SQLI:
        for path, ops in spec["paths"].items():
            op = ops.get("get")
            if not op:
                continue
            params = {p["name"]: payload for p in op.get("parameters", []) if p["in"] == "query"}
            if params:
                r = env.get(re.sub(r"\{[^}]+\}", str(pid), path), "admin", params=params)
                assert r.status_code < 500, (path, payload)
                assert "sql" not in r.text.lower() and "syntax" not in r.text.lower()
        body = {**copy.deepcopy(EVIDENCE), "notes": payload, "source": payload, "cohort": payload}
        assert env.post(f"/products/{pid}/evidence", "analyst", json=body).status_code in (200, 422)
        assert env.post("/products", "approver", json=env.product_body(name=payload[:100])).status_code in (200, 409, 422)
    after = {t: env.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert after["decision_versions"] >= before["decision_versions"] and after["products"] >= before["products"]
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] >= 1                  # nothing was dropped
    stored = [r[0] for r in env.conn.execute("SELECT notes FROM evidence")]
    assert all(s in SQLI or s == "" for s in stored)                                              # verbatim: data, not syntax


def test_the_model_is_given_no_tools_and_its_allow_list_is_empty():
    assert toolguard.MODEL_TOOL_ALLOWLIST == frozenset()
    source = (ROOT / "app" / "agent.py").read_text(encoding="utf-8")
    assert not re.search(r"\btools\s*=|tool_choice|mcp_servers|extra_headers|thinking\s*=", source)
    assert source.count("messages.parse(") == 1 and "toolguard.check_model_request(" in source
    sdk_calls = [rel(p) for p in APP if re.search(r"\bmessages\.(create|parse|stream)\(|anthropic\.Anthropic\(", p.read_text(encoding="utf-8"))]
    assert sdk_calls == ["app/agent.py"]                                                          # the one place a model is reached


def test_the_policy_table_is_the_only_list_of_what_can_be_called():
    """Default deny: a route with no entry in the policy table is refused whatever the caller's role."""
    from fastapi import APIRouter
    env = Env(raise_server_exceptions=False)
    included, direct = APIRouter(), APIRouter()

    @included.get("/added-later")
    def added_later():
        return {"hello": "world"}

    @env.app.get("/added-directly")
    def added_directly():
        return {"hello": "world"}
    env.app.include_router(included)            # newer FastAPI hides what this adds behind one wrapper entry
    for path in ("/added-later", "/added-directly"):
        r = env.get(path, "admin")
        assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN" and "hello" not in r.text, path
        assert env.client.get(path).status_code == 401                 # a stranger is asked to sign in, as for any path
    assert env.get("/products", "viewer").status_code == 200           # the listed routes are unaffected
    assert env.get("/still-missing", "admin").status_code == 404
