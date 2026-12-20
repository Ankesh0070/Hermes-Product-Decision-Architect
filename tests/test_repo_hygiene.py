"""Secrets, .env files and database files must never be committed (scripts/check_repo_hygiene.py + .gitignore).

Every secret-shaped string below is assembled at run time, so this file is not itself a finding.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_repo_hygiene as hygiene   # noqa: E402

HAS_GIT = shutil.which("git") is not None and hygiene.is_git_repo(ROOT) if shutil.which("git") else False
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

FAKE = {
    "Anthropic API key": "sk-ant-" + "a1B2" * 8,
    "Hermes API key": "hpk_" + "Zx9_" * 11,
    "private key block": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "AWS access key id": "AKIA" + "ABCD1234EFGH5678"[:16],
    "GitHub token": "ghp_" + "k" * 36,
    "Slack token": "xox" + "b-" + "1234567890-abcdef",
    "key assigned in a config line": "ANTHROPIC_API_KEY=" + "q" * 24,
}


# ======================= the detector (unit) =======================
@pytest.mark.parametrize("rule", sorted(FAKE))
def test_each_kind_of_secret_is_detected_with_its_line_number(rule):
    text = f"line one\nthe value is {FAKE[rule]} right here\nline three\n"
    assert (rule, 2) in list(hygiene.find_secrets(text))


def test_findings_never_contain_the_secret_itself():
    for rule, secret in FAKE.items():
        for found_rule, line in hygiene.find_secrets(secret):
            assert isinstance(found_rule, str) and isinstance(line, int) and secret not in found_rule


@pytest.mark.parametrize("line", [
    "ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=   # your key goes here", "ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}",
    "ANTHROPIC_API_KEY=<paste key>", 'ANTHROPIC_API_KEY="$KEY"', "HERMES_API_KEYS_FILE=/etc/hermes/keys.json",
    "HERMES_API_KEY=", "HERMES_API_KEYS=[]", "os.getenv('ANTHROPIC_API_KEY')", "api_key = None", "sk-ant-short", "hpk_tooshort",
    "-----BEGIN CERTIFICATE-----", "AKIA is a prefix", "a normal sentence about keys and tokens",
])
def test_placeholders_and_ordinary_text_are_not_flagged(line):
    assert list(hygiene.find_secrets(line)) == []


@pytest.mark.parametrize("path", [".env", "config/.env", ".env.local", ".env.production", "hermes.db", "data/hermes.db", "x.sqlite", "x.sqlite3",
                                  "hermes.db-wal", "hermes.db-shm", "x.db-journal", "server.pem", "private.key", "cert.p12", "cert.pfx",
                                  "id_rsa", "id_ed25519.pub", "secrets/prod.txt", "deploy/secrets/token", "keys.json", "api_keys.json",
                                  "prod_api_keys.json", "ops/apikeys-prod.json"])
def test_dangerous_file_names_are_flagged(path):
    assert hygiene.forbidden_path(path)


@pytest.mark.parametrize("path", [".env.example", ".env.sample", "app/api.py", "docs/SECURITY.md", "tests/conftest.py", "README.md",
                                  "scripts/check_repo_hygiene.py", "app/schema.sql", "config/keys.example.json", ".gitignore",
                                  "secretsanta.txt", "app/hardening/keytool.py"])
def test_normal_files_are_not(path):
    assert hygiene.forbidden_path(path) is None


def test_windows_style_separators_are_understood():
    assert hygiene.forbidden_path("config\\.env") and hygiene.forbidden_path("deploy\\secrets\\k.txt")


# ======================= a real git repo, built in a temp dir =======================
def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**__import__("os").environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    shutil.copy(ROOT / ".gitignore", tmp_path / ".gitignore")
    (tmp_path / "ok.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("ANTHROPIC_API_KEY=\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    return tmp_path


@needs_git
def test_a_clean_repo_passes(repo):
    assert hygiene.check(repo) == []


@needs_git
@pytest.mark.parametrize("name", [".env", ".env.local", "hermes.db", "local.sqlite3", "hermes.db-wal", "server.pem", "api_keys.json"])
def test_gitignore_keeps_dangerous_files_out_of_a_normal_git_add(repo, name):
    (repo / name).write_text("x", encoding="utf-8")
    git(repo, "add", "-A")                                        # what a careless `git add .` does
    assert name not in git(repo, "ls-files").stdout.split()


@needs_git
@pytest.mark.parametrize("name", [".env", "hermes.db", "secrets/token.txt", "server.pem"])
def test_force_adding_a_dangerous_file_is_caught(repo, name):
    path = repo / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("harmless text", encoding="utf-8")
    git(repo, "add", "-f", name)
    problems = hygiene.check(repo)
    assert any(name in p and "tracked" in p for p in problems), problems


@needs_git
def test_a_secret_inside_an_ordinary_file_is_caught_and_not_echoed(repo):
    (repo / "settings.py").write_text(f"x = 1\nKEY = '{FAKE['Anthropic API key']}'\n", encoding="utf-8")
    git(repo, "add", "settings.py")
    problems = hygiene.check(repo)
    assert problems == ["settings.py:2: looks like a Anthropic API key; remove it and rotate the credential"]
    assert FAKE["Anthropic API key"] not in "\n".join(problems)


@needs_git
def test_binary_and_huge_files_are_skipped_not_crashed_on(repo):
    (repo / "blob.bin").write_bytes(b"\x00\x01" + FAKE["Hermes API key"].encode())
    (repo / "big.txt").write_text("a" * (hygiene.MAX_SCAN_BYTES + 10), encoding="utf-8")
    git(repo, "add", "blob.bin", "big.txt")
    assert hygiene.check(repo) == []


@needs_git
def test_a_weakened_gitignore_is_itself_a_finding(repo):
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    git(repo, "add", ".gitignore")
    problems = hygiene.check(repo)
    for must in (".env", "hermes.db", "server.pem", "api_keys.json"):
        assert f".gitignore does not ignore {must}" in problems


@needs_git
def test_ignoring_the_example_file_is_a_finding(repo):
    with open(repo / ".gitignore", "a", encoding="utf-8") as f:
        f.write("\n.env.example\n")
    assert ".gitignore ignores .env.example, which must stay committed" in hygiene.check(repo)


@needs_git
def test_command_line_exit_codes(repo, capsys):
    assert hygiene.main(["--root", str(repo)]) == 0 and "repo hygiene ok" in capsys.readouterr().out
    (repo / ".env").write_text("x", encoding="utf-8")
    git(repo, "add", "-f", ".env")
    assert hygiene.main(["--root", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "HYGIENE: .env" in out and "1 problem(s) found" in out


def test_outside_a_git_repository_it_is_a_no_op(tmp_path, capsys):
    assert hygiene.main(["--root", str(tmp_path)]) == 0
    assert "nothing to check" in capsys.readouterr().err


# ======================= this very repository =======================
@pytest.mark.skipif(not HAS_GIT, reason="not a git checkout")
def test_this_repository_is_clean():
    assert hygiene.check(ROOT) == []


@pytest.mark.skipif(not HAS_GIT, reason="not a git checkout")
def test_no_environment_database_or_key_file_is_tracked_here():
    tracked = hygiene.tracked_files(ROOT)
    assert ".env.example" in tracked
    assert not [f for f in tracked if hygiene.forbidden_path(f)]


def test_the_env_example_documents_the_security_settings_with_no_values():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ("HERMES_ENV", "HERMES_AUTH_MODE", "HERMES_API_KEYS_FILE", "HERMES_API_KEY", "HERMES_RATE_LIMIT_PER_MINUTE",
                 "HERMES_MAX_BODY_BYTES", "HERMES_REQUIRE_IDEMPOTENCY_KEY", "ANTHROPIC_API_KEY"):
        assert name in text, f"{name} is not documented in .env.example"
    assigned = {line.split("=", 1)[0]: line.split("=", 1)[1] for line in text.splitlines() if "=" in line and not line.startswith("#")}
    assert assigned["ANTHROPIC_API_KEY"] == "" and assigned["HERMES_API_KEY"] == "" and assigned["HERMES_API_KEYS_FILE"] == ""
    assert "HERMES_AUTH_MODE=disabled" not in [ln for ln in text.splitlines() if not ln.startswith("#")]   # the unsafe mode is opt-in only
