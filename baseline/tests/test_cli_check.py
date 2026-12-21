import subprocess
import sys
from pathlib import Path

import pytest

from conftest import fake_anthropic_key, fake_aws_key, fake_project_key
from secbase.cli import check

SRC = Path(check.__file__).resolve().parents[2]


def project(tmp_path, files: dict) -> Path:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return tmp_path


def run(root, **kw):
    return check.run_checks(root, **kw)


def kinds(findings, level=None):
    return {(f.check, f.level) for f in findings if level in (None, f.level)}


GOOD_GITIGNORE = ".env\n*.db\n*.sqlite\n*.sqlite3\n*.pem\n*.key\n*.p12\n"


class TestCleanProject:
    def test_a_clean_project_has_no_findings(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "app/main.py": "def main():\n    return 1\n", "README.md": "# hello\n"})
        assert run(root) == []

    def test_main_returns_zero(self, tmp_path, capsys):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "a.py": "x = 1\n"})
        assert check.main(["check", str(root)]) == 0
        assert "0 error(s)" in capsys.readouterr().out


class TestSecrets:
    def test_credentials_are_found_and_never_printed(self, tmp_path, capsys):
        secret = fake_anthropic_key()
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "config.py": f'KEY = "{secret}"\n', "aws.txt": f"id {fake_aws_key()}\n"})
        assert check.main(["check", str(root)]) == 1
        out = capsys.readouterr().out
        assert "config.py:1" in out and "aws.txt:1" in out
        assert secret not in out and fake_aws_key() not in out

    def test_a_projects_own_key_prefix(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "seed.py": f'K = "{fake_project_key("shk_")}"\n'})
        assert not run(root)
        assert ("secrets", check.ERROR) in kinds(run(root, key_prefixes=("shk_",)))

    def test_ordinary_text_and_hashes_are_not_flagged(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "notes.md": "password reset volume dropped 7%\nsha 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08\n"})
        assert run(root) == []


class TestForbiddenFiles:
    @pytest.mark.parametrize("name", [".env", ".env.production", "data/app.db", "x.sqlite3", "certs/server.pem", "id_rsa", "debug.log", "static/app.js.map"])
    def test_forbidden_files(self, tmp_path, name):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, name: "x"})
        assert ("forbidden-file", check.ERROR) in kinds(run(root))

    @pytest.mark.parametrize("name", [".env.example", ".env.sample", ".env.template"])
    def test_env_examples_are_allowed(self, tmp_path, name):
        assert not run(project(tmp_path, {".gitignore": GOOD_GITIGNORE, name: "A_SETTING=changeme\n"}))


class TestSourceMapsAndBundles:
    REFERENCE = "//# source" + "MappingURL=app.js.map"

    def test_a_reference_in_shipped_code_is_an_error(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "static/app.js": f"console.log(1)\n{self.REFERENCE}\n"})
        assert ("source-map", check.ERROR) in kinds(run(root))

    def test_tests_and_docs_may_mention_it(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "tests/test_x.py": f"S = '{self.REFERENCE}'\n", "docs/notes.md": self.REFERENCE})
        assert ("source-map", check.ERROR) not in kinds(run(root))

    def test_a_minified_script_is_a_warning(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "static/vendor.js": "var a=" + "1+" * 4000 + "1;\n"})
        assert ("bundle", check.WARNING) in kinds(run(root))

    def test_this_tool_does_not_flag_itself(self):
        assert not [f for f in check.check_text("src/secbase/cli/check.py", Path(check.__file__).read_text(encoding="utf-8"), check.Profile())]


class TestGitignore:
    def test_missing_entries_are_warnings(self, tmp_path):
        root = project(tmp_path, {".gitignore": "node_modules\n", "a.py": "x=1\n"})
        assert {f.detail for f in run(root) if f.check == "gitignore"} >= {"does not ignore .env", "does not ignore database files"}

    def test_no_gitignore_at_all(self, tmp_path):
        assert ("gitignore", check.WARNING) in kinds(run(project(tmp_path, {"a.py": "x=1\n"})))


class TestCodeRisk:
    @pytest.mark.parametrize("source,needle", [
        ("eval(input())", "eval"), ("exec(code)", "exec"), ("import subprocess\nsubprocess.run(cmd, shell=True)", "shell=True"),
        ("import requests\nrequests.get(u, verify=False)", "TLS"), ("import pickle\npickle.loads(b)", "pickle"),
        ("import yaml\nyaml.load(s)", "yaml.load"), ("app.run(debug=True)", "debug"),
        ("from fastapi import FastAPI\napp = FastAPI(debug=True)", "debug"),
        ('app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)', "every origin together"),
        ('app.run(host="0.0.0.0")', "every network interface"),
    ])
    def test_risky_calls_are_reported(self, tmp_path, source, needle):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "service.py": source + "\n"})
        assert any(needle in f.detail for f in run(root) if f.check == "code-risk"), source

    @pytest.mark.parametrize("source", ["import yaml\nyaml.safe_load(s)", "import yaml\nyaml.load(s, Loader=yaml.SafeLoader)", "x = eval_score(1)",
                                        "import subprocess\nsubprocess.run(['ls'], shell=False)", 'app.add_middleware(CORSMiddleware, allow_origins=["https://a.example"])',
                                        "requests.get(u, verify=True)"])
    def test_safe_variants_are_not(self, tmp_path, source):
        assert not [f for f in run(project(tmp_path, {".gitignore": GOOD_GITIGNORE, "service.py": source + "\n"})) if f.check == "code-risk"]

    def test_tests_are_exempt(self, tmp_path):
        assert not run(project(tmp_path, {".gitignore": GOOD_GITIGNORE, "tests/test_a.py": "eval('1')\n", "conftest.py": "exec('x=1')\n"}))

    def test_unparseable_python_does_not_crash_the_check(self, tmp_path):
        assert run(project(tmp_path, {".gitignore": GOOD_GITIGNORE, "broken.py": "def (:\n"})) == []

    def test_cors_wildcard_without_credentials_is_a_warning(self, tmp_path):
        findings = run(project(tmp_path, {".gitignore": GOOD_GITIGNORE, "a.py": 'app.add_middleware(CORSMiddleware, allow_origins=["*"])\n'}))
        assert ("code-risk", check.WARNING) in kinds(findings) and ("code-risk", check.ERROR) not in kinds(findings)


class TestRunner:
    def test_warnings_fail_only_with_strict(self, tmp_path):
        root = project(tmp_path, {"a.py": "x = 1\n"})                       # no .gitignore: a warning
        assert check.main(["check", str(root)]) == 0
        assert check.main(["check", str(root), "--strict"]) == 1

    def test_only_selects_checks(self, tmp_path):
        root = project(tmp_path, {".env": "x", "a.py": "eval('1')\n"})
        assert {f.check for f in run(root, only={"forbidden-file"})} == {"forbidden-file"}

    def test_missing_path_is_status_two(self, tmp_path):
        assert check.main(["check", str(tmp_path / "nope")]) == 2

    def test_no_subcommand_prints_help(self, capsys):
        assert check.main([]) == 2

    def test_large_and_binary_files_are_skipped(self, tmp_path):
        secret = fake_anthropic_key()
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "big.txt": ("x" * 2_000_000 + secret).encode(), "bin.dat": b"\x00\x01" + secret.encode()})
        assert run(root) == []

    def test_symlinks_are_not_followed(self, tmp_path):
        outside = tmp_path / "outside" / "secret.txt"
        outside.parent.mkdir()
        outside.write_text(fake_anthropic_key(), encoding="utf-8")
        inside = tmp_path / "proj"
        inside.mkdir()
        (inside / ".gitignore").write_text(GOOD_GITIGNORE, encoding="utf-8")
        try:
            (inside / "link.txt").symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks here")
        assert run(inside) == []

    def test_as_a_module_from_a_clean_environment(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "a.py": "x = 1\n"})
        proc = subprocess.run([sys.executable, "-m", "secbase", "check", str(root)], capture_output=True, text=True, cwd=str(tmp_path),
                              env={"PYTHONPATH": str(SRC), "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}, timeout=60)
        assert proc.returncode == 0 and "0 error(s)" in proc.stdout, proc.stderr

    def test_git_tracked_files_only(self, tmp_path):
        root = project(tmp_path, {".gitignore": GOOD_GITIGNORE, "ok.py": "x = 1\n", ".env": "SECRET=" + fake_anthropic_key()})
        try:
            subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", ".gitignore", "ok.py"], cwd=root, check=True, capture_output=True)    # .env is NOT added
        except (OSError, subprocess.CalledProcessError):
            pytest.skip("git is not available")
        assert run(root) == []
