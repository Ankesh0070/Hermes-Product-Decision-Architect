"""Fail if a secret, .env file or database file is (about to be) committed.

    python scripts/check_repo_hygiene.py            # checks every file git tracks (the index, so staged files count)

What it checks
  1. tracked file NAMES: .env files, *.db / *.sqlite*, private keys and certificates, key stores, secrets/ folders
  2. tracked file CONTENT: API-key and token shapes (Anthropic, Groq, Google, Hermes, GitHub, AWS, Slack, private-key
     blocks)
  3. .gitignore actually ignores the dangerous names (and does not ignore .env.example)
  4. no source maps or minified bundles are tracked, and no file points at one (a source map hands anyone the original
     source of whatever front end it belongs to; Hermes ships no browser code, so none is expected)

It never prints a matched value, only the rule and file:line, so a CI log cannot leak what it found.
Used by tests/test_repo_hygiene.py, by CI, and as an optional pre-commit hook (scripts/git-hooks/pre-commit).
"""
import argparse
import fnmatch
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

MAX_SCAN_BYTES = 1_000_000

SECRET_PATTERNS = {
    "Anthropic API key": re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    "Groq API key": re.compile(r"gsk_[A-Za-z0-9]{40,}"),
    "Google API key": re.compile(r"AIza[0-9A-Za-z_\-]{35}|\bAQ\.[0-9A-Za-z_\-]{30,}"),   # AQ.: Google's auth keys
    "Hermes API key": re.compile(r"hpk_[A-Za-z0-9_\-]{30,}"),
    "private key block": re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    "AWS access key id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "key assigned in a config line": re.compile(r"\b(?:ANTHROPIC_API_KEY|GROQ_API_KEY|GEMINI_API_KEY|GOOGLE_API_KEY|HERMES_API_KEYS?)\s*=\s*[^\s#\"'<$]{12,}"),
}

BUNDLE_NAMES = ("*.map", "*.js.map", "*.css.map", "*.min.js", "*.min.css", "*.bundle.js", "*.chunk.js")
SOURCE_MAP_REFERENCE = re.compile(r"(?:/[/*]|/\*)[#@]\s*sourceMappingURL\s*=")

FORBIDDEN_NAMES = ("*.db", "*.db-wal", "*.db-shm", "*.db-journal", "*.sqlite", "*.sqlite3", "*.pem", "*.key",
                   "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "id_ecdsa*", "keys.json", "*api_keys*.json",
                   "*apikeys*.json")
ENV_ALLOWED = {".env.example", ".env.sample", ".env.template"}
MUST_BE_IGNORED = (".env", ".env.local", ".env.production", "hermes.db", "hermes.db-wal", "hermes.db-shm",
                   "data.sqlite3", "server.pem", "private.key", "api_keys.json", "keys.json",
                   "backups/hermes-20261220T100000Z.db", "backups/hermes-20261220T100000Z.db.manifest.json",
                   "crash-image-20261220T100000Z/hermes.db", "hermes.pre-restore-20261220T100000Z.db")
MUST_NOT_BE_IGNORED = (".env.example",)


def forbidden_path(path: str):
    """Return the reason a tracked path is not allowed, or None."""
    p = PurePosixPath(path.replace("\\", "/"))
    name = p.name
    if name == ".env" or (name.startswith(".env.") and name not in ENV_ALLOWED):
        return "environment file"
    if "secrets" in p.parts[:-1]:
        return "file inside a secrets/ folder"
    if name.endswith(".example.json"):
        return None
    for pattern in FORBIDDEN_NAMES:
        if fnmatch.fnmatch(name, pattern):
            return f"forbidden file type ({pattern})"
    for pattern in BUNDLE_NAMES:
        if fnmatch.fnmatch(name, pattern):
            return f"source map or minified bundle ({pattern})"
    return None


def find_secrets(text: str):
    """Yield (rule, line_number) for every secret-shaped string. Values are deliberately not returned."""
    for number, line in enumerate(text.splitlines(), 1):
        for rule, regex in SECRET_PATTERNS.items():
            if regex.search(line):
                yield rule, number


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=False)


def is_git_repo(root: Path) -> bool:
    try:
        return _git(root, "rev-parse", "--is-inside-work-tree").returncode == 0
    except FileNotFoundError:
        return False


def tracked_files(root: Path) -> list:
    out = _git(root, "ls-files", "-z").stdout.decode("utf-8", "replace")
    return [f for f in out.split("\0") if f]


def check(root: Path) -> list:
    """Return a list of human-readable problems (empty = clean)."""
    problems = []
    for rel in tracked_files(root):
        reason = forbidden_path(rel)
        if reason:
            problems.append(f"{rel}: tracked {reason}; remove it from git (git rm --cached) and keep it ignored")
        path = root / rel
        try:
            if not path.is_file() or path.stat().st_size > MAX_SCAN_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data:
            continue
        text = data.decode("utf-8", "replace")
        for rule, number in find_secrets(text):
            problems.append(f"{rel}:{number}: looks like a {rule}; remove it and rotate the credential")
        for number, line in enumerate(text.splitlines(), 1):
            if SOURCE_MAP_REFERENCE.search(line) and not rel.startswith(("tests/", "scripts/")):
                problems.append(f"{rel}:{number}: points at a source map; build without source maps")
    for name in MUST_BE_IGNORED:
        if _git(root, "check-ignore", "-q", "--no-index", name).returncode != 0:
            problems.append(f".gitignore does not ignore {name}")
    for name in MUST_NOT_BE_IGNORED:
        if _git(root, "check-ignore", "-q", "--no-index", name).returncode == 0:
            problems.append(f".gitignore ignores {name}, which must stay committed")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=".", help="repository root (default: current directory)")
    root = Path(parser.parse_args(argv).root).resolve()
    if not is_git_repo(root):
        print("not a git repository (or git is missing): nothing to check", file=sys.stderr)
        return 0
    problems = check(root)
    for problem in problems:
        print(f"HYGIENE: {problem}")
    if problems:
        print(f"{len(problems)} problem(s) found")
        return 1
    print(f"repo hygiene ok: {len(tracked_files(root))} tracked files checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
