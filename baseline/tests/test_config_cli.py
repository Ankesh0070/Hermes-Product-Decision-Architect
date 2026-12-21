"""`secbase init` and `secbase validate-config`, through the same entry point the installed command uses."""
import json
from datetime import date, timedelta

import pytest

from secbase.__main__ import main
from secbase.cli.config_cmd import init_config, validate_file
from secbase.config import PRESETS, load_config, preset


def run(capsys, *argv):
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize("kind", sorted(PRESETS))
def test_init_writes_a_file_that_validates(tmp_path, capsys, kind):
    target = tmp_path / "secbase.config.json"
    code, out, err = run(capsys, "init", "--kind", kind, "--name", "demo-app", "--out", str(target))
    assert code == 0 and "wrote" in out and err == ""
    assert load_config(target).name == "demo-app"
    code, out, _ = run(capsys, "validate-config", str(target), "--strict")
    assert code == 0 and "0 error(s), 0 warning(s)" in out


def test_init_never_overwrites(tmp_path, capsys):
    target = tmp_path / "c.json"
    target.write_text("keep me", encoding="utf-8")
    code, out, err = run(capsys, "init", "--kind", "api", "--out", str(target))
    assert code == 2 and "already exists" in err and out == ""
    assert target.read_text(encoding="utf-8") == "keep me"


def test_init_takes_the_project_name_from_the_folder(tmp_path):
    folder = tmp_path / "Shop_API Service"
    folder.mkdir()
    code, lines = init_config("api", None, str(folder / "c.json"))
    assert code == 0 and load_config(folder / "c.json").name == "shop-api-service"
    odd = tmp_path / "1234"
    odd.mkdir()
    assert init_config("api", None, str(odd / "c.json"))[0] == 0
    assert load_config(odd / "c.json").name == "my-project"                    # a folder name that is no valid name falls back


def test_init_refuses_a_bad_name_and_a_bad_kind(tmp_path):
    assert init_config("api", "Bad Name", str(tmp_path / "a.json"))[0] == 2
    assert init_config("nonsense", "ok-app", str(tmp_path / "b.json"))[0] == 2
    assert not (tmp_path / "a.json").exists() and not (tmp_path / "b.json").exists()


def test_init_into_a_missing_folder_is_a_clean_error(tmp_path):
    code, lines = init_config("api", "ok-app", str(tmp_path / "nope" / "c.json"))
    assert code == 2 and lines[0].startswith("ERROR cannot write")


def test_argparse_errors_are_exit_codes_not_tracebacks(capsys):
    assert run(capsys, "init", "--kind", "bogus")[0] == 2
    assert run(capsys, "validate-config")[0] == 2


def test_validate_exit_codes(tmp_path, capsys):
    good = tmp_path / "good.json"
    good.write_text(json.dumps(preset("api")), encoding="utf-8")
    assert run(capsys, "validate-config", str(good))[0] == 0

    bad = tmp_path / "bad.json"
    data = preset("api")
    data["limts"] = {}
    bad.write_text(json.dumps(data), encoding="utf-8")
    code, out, _ = run(capsys, "validate-config", str(bad))
    assert code == 1 and "unknown_key" in out and "limits" in out                # the hint

    code, out, err = run(capsys, "validate-config", str(tmp_path / "missing.json"))
    assert code == 2 and "unreadable" in err

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert run(capsys, "validate-config", str(broken))[0] == 2


def test_strict_makes_warnings_fail(tmp_path, capsys):
    data = preset("api")
    data["overrides"] = [{"id": "rate.unlimited", "reason": "documented for the audit trail", "owner": "platform-team",
                          "expires": (date.today() + timedelta(days=30)).isoformat()}]
    path = tmp_path / "c.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    code, out, _ = run(capsys, "validate-config", str(path))
    assert code == 0 and "unused_override" in out
    assert run(capsys, "validate-config", str(path), "--strict")[0] == 1


def test_validate_uses_the_date_it_is_given(tmp_path):
    data = preset("api")
    data["limits"] = {"rate_read_per_min": 0}
    data["overrides"] = [{"id": "rate.unlimited", "reason": "documented for the audit trail", "owner": "platform-team", "expires": "2027-01-10"}]
    path = tmp_path / "c.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert validate_file(str(path), today=date(2026, 12, 21))[0] == 0
    code, lines = validate_file(str(path), today=date(2027, 1, 11))
    assert code == 1 and any("override_expired" in line for line in lines)


def test_output_never_contains_a_value_from_the_file(tmp_path, capsys):
    data = preset("api")
    data["limits"] = {"body_bytes": "SECRET-VALUE-123"}
    data["SECRET-KEY-456"] = 1
    path = tmp_path / "c.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    code, out, err = run(capsys, "validate-config", str(path))
    assert code == 1 and "SECRET-VALUE-123" not in out + err
    assert "SECRET-KEY-456" in out                                         # a key name is a path, and is how you find the mistake


def test_other_commands_still_go_to_check(tmp_path, capsys):
    (tmp_path / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".env\n*.db\n*.sqlite\n*.sqlite3\n__pycache__/\n", encoding="utf-8")
    code, out, _ = run(capsys, "check", str(tmp_path))
    assert code in (0, 1) and "secbase check:" in out
    assert run(capsys, )[0] == 2                                          # no command: the original behaviour, a usage message and code 2
