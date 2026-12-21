"""`python -m secbase check [PATH]`: the repository-level checks, for any project, with no dependency and no network.

It reads the files git tracks (or, outside a git repository, the files under PATH) and reports:

  secrets          a credential-shaped string in a tracked file (the rules of core.redaction; add your own key prefix with --key-prefix)
  forbidden-file   a tracked .env, database file, private key, certificate bundle, log, or source map
  source-map       a reference to a source map in shipped code (it lets anyone rebuild the original source from a bundle)
  bundle           a minified or bundled script tracked in the repository (check that its source map is not published with it)
  gitignore        a .gitignore that does not cover the files above
  code-risk        Python that disables a safeguard: eval/exec, shell=True, TLS verification off, pickle/yaml.load of data, debug mode
                   on, CORS "*" together with credentials, a hard-coded host binding to every interface in an app factory

Findings print as `LEVEL check path:line detail`. The matched text is never printed (it would put the secret in your CI log).
Exit status: 0 nothing to fix, 1 at least one ERROR (and with --strict, any WARNING), 2 the check could not run.

This is a tripwire for the common mistakes, not an audit: it cannot see a secret with no recognisable shape, a vulnerable
dependency, or a misconfigured server. docs/DEPLOYMENT_CHECKLIST.md covers what a file check cannot.
"""
import argparse
import ast
import fnmatch
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from ..core import redaction
from ..profile import Profile

ERROR, WARNING = "ERROR", "WARNING"
MAX_TEXT_BYTES = 1_000_000
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".pytest_cache", ".tox", "dist", "build", ".idea", ".vscode"}
ENV_ALLOWED = {".env.example", ".env.sample", ".env.template", ".env.dist"}
FORBIDDEN_NAMES = ("*.db", "*.sqlite", "*.sqlite3", "*.pem", "*.p12", "*.pfx", "*.jks", "id_rsa", "id_rsa.*", "id_ed25519", "id_ed25519.*", "*.log", "*.map")
GITIGNORE_NEEDS = {".env": (".env", ".env*", "*.env"), "database files": ("*.db", "*.sqlite", "*.sqlite3"), "private keys": ("*.pem", "*.key", "*.p12")}
TEST_PARTS = {"tests", "test", "testing", "scripts", "docs", "examples", "templates"}
# built from pieces so that this file does not contain the very string it searches for
SOURCE_MAP_REFERENCE = re.compile(r"(?:/[/*]|/\*)[#@]\s*source" + "MappingURL" + r"\s*=")


@dataclass(frozen=True)
class Finding:
    level: str
    check: str
    path: str
    line: int
    detail: str

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{self.level} {self.check} {where} {self.detail}"


def list_files(root: Path) -> list:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=str(root), capture_output=True, timeout=60, check=True).stdout
        names = [n for n in out.decode("utf-8", "replace").split("\0") if n]
        if names:
            return sorted(names)
    except (OSError, subprocess.SubprocessError):
        pass
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            found.append(os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/"))
    return sorted(found)


def _is_test_path(rel: str) -> bool:
    parts = set(rel.lower().split("/")[:-1])
    name = rel.rsplit("/", 1)[-1].lower()
    return bool(parts & TEST_PARTS) or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def _read(root: Path, rel: str) -> Optional[str]:
    path = root / rel
    try:
        if path.is_symlink() or path.stat().st_size > MAX_TEXT_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:2048]:
        return None
    return data.decode("utf-8", "replace")


def check_forbidden_files(files: Iterable[str]) -> list:
    out = []
    for rel in files:
        name = rel.rsplit("/", 1)[-1]
        if name == ".env" or (name.startswith(".env.") and name not in ENV_ALLOWED):
            out.append(Finding(ERROR, "forbidden-file", rel, 0, "an environment file is tracked: it holds secrets"))
        elif any(fnmatch.fnmatch(name, pattern) for pattern in FORBIDDEN_NAMES):
            kind = "a source map is tracked" if name.endswith(".map") else "a file that normally holds secrets or local state is tracked"
            out.append(Finding(ERROR, "forbidden-file", rel, 0, kind))
    return out


def check_gitignore(root: Path) -> list:
    path = root / ".gitignore"
    if not path.is_file():
        return [Finding(WARNING, "gitignore", ".gitignore", 0, "there is no .gitignore")]
    lines = {ln.strip().lstrip("/") for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip() and not ln.startswith("#")}
    return [Finding(WARNING, "gitignore", ".gitignore", 0, f"does not ignore {what}") for what, options in GITIGNORE_NEEDS.items() if not lines & set(options)]


def check_text(rel: str, text: str, profile: Profile) -> list:
    out = []
    in_tests = _is_test_path(rel)
    is_code = rel.lower().endswith((".js", ".mjs", ".cjs", ".css", ".html", ".htm", ".ts", ".jsx", ".tsx"))
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > 5000 and is_code and not in_tests:
            out.append(Finding(WARNING, "bundle", rel, number, "a very long line: a minified or bundled script is tracked"))
            break
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > 20000:
            continue
        for kind in redaction.secret_kinds(line, business_text=True, profile=profile):
            out.append(Finding(ERROR, "secrets", rel, number, f"looks like a credential ({kind})"))
        if SOURCE_MAP_REFERENCE.search(line) and not in_tests:
            out.append(Finding(ERROR, "source-map", rel, number, "references a source map"))
    return out


def _keyword(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is_true(node) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _callee(call: ast.Call) -> str:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        base = f.value.id if isinstance(f.value, ast.Name) else ""
        return f"{base}.{f.attr}" if base else f.attr
    return ""


def check_python(rel: str, text: str) -> list:
    if _is_test_path(rel):
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name, line = _callee(node), node.lineno
        if name in ("eval", "exec"):
            out.append(Finding(ERROR, "code-risk", rel, line, f"{name}() runs text as code"))
        elif _is_true(_keyword(node, "shell")):
            out.append(Finding(ERROR, "code-risk", rel, line, "shell=True hands a string to a shell"))
        elif _is_false(_keyword(node, "verify")) or _is_false(_keyword(node, "verify_ssl")):
            out.append(Finding(ERROR, "code-risk", rel, line, "TLS certificate verification is turned off"))
        elif name in ("pickle.load", "pickle.loads", "marshal.loads", "shelve.open", "dill.loads"):
            out.append(Finding(ERROR, "code-risk", rel, line, f"{name} on data can run code"))
        elif name == "yaml.load" and _keyword(node, "Loader") is None and len(node.args) < 2:
            out.append(Finding(ERROR, "code-risk", rel, line, "yaml.load without a safe Loader can run code"))
        elif _is_true(_keyword(node, "debug")) and (name.endswith(".run") or name in ("FastAPI", "Starlette", "Flask", "Quart")):
            out.append(Finding(WARNING, "code-risk", rel, line, "debug mode is on: it serves stack traces and sometimes a console"))
        elif name.endswith("add_middleware") or name == "CORSMiddleware":
            origins = _keyword(node, "allow_origins")
            wildcard = isinstance(origins, (ast.List, ast.Tuple)) and any(isinstance(e, ast.Constant) and e.value == "*" for e in origins.elts)
            if wildcard and _is_true(_keyword(node, "allow_credentials")):
                out.append(Finding(ERROR, "code-risk", rel, line, 'CORS allows every origin together with credentials'))
            elif wildcard:
                out.append(Finding(WARNING, "code-risk", rel, line, 'CORS allows every origin'))
        elif name.endswith(".run") and any(isinstance(k.value, ast.Constant) and k.value.value == "0.0.0.0" for k in node.keywords if k.arg == "host"):
            out.append(Finding(WARNING, "code-risk", rel, line, "binds to every network interface; put it behind a proxy or bind to localhost"))
    return out


def run_checks(root: Path, *, key_prefixes: tuple = (), only: Optional[set] = None) -> list:
    profile = Profile(name="check", key_prefixes=tuple(key_prefixes))
    files = list_files(root)
    findings = list(check_forbidden_files(files)) + check_gitignore(root)
    for rel in files:
        text = _read(root, rel)
        if text is None:
            continue
        findings += check_text(rel, text, profile)
        if rel.endswith(".py"):
            findings += check_python(rel, text)
    if only:
        findings = [f for f in findings if f.check in only]
    return sorted(findings, key=lambda f: (f.level != ERROR, f.check, f.path, f.line))


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="secbase", description="Repository security checks (no network, nothing is printed that could be a secret).")
    sub = parser.add_subparsers(dest="command")
    check = sub.add_parser("check", help="scan a repository")
    check.add_argument("path", nargs="?", default=".")
    check.add_argument("--key-prefix", action="append", default=[], help="a key prefix of your own, such as shk_ (repeatable)")
    check.add_argument("--only", action="append", default=[], help="run only this check (repeatable)")
    check.add_argument("--strict", action="store_true", help="warnings fail the run too")
    args = parser.parse_args(argv)
    if args.command != "check":
        parser.print_help()
        return 2
    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"ERROR cannot read {root}", file=sys.stderr)
        return 2
    try:
        findings = run_checks(root, key_prefixes=tuple(args.key_prefix), only=set(args.only) or None)
    except ValueError as err:
        print(f"ERROR {err}", file=sys.stderr)
        return 2
    for f in findings:
        print(f)
    errors = sum(f.level == ERROR for f in findings)
    warnings = len(findings) - errors
    print(f"secbase check: {errors} error(s), {warnings} warning(s) in {len(list_files(root))} file(s)")
    return 1 if errors or (args.strict and warnings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
