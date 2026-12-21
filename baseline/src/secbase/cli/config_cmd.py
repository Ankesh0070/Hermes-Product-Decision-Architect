"""The configuration commands. They return (exit code, lines) and print nothing: `secbase.__main__` prints the lines.

    secbase init --kind api --name shop-api [--out secbase.config.json]
    secbase validate-config secbase.config.json [--strict]

Exit codes: 0 fine, 1 the file has errors (or warnings with --strict), 2 the command itself could not run (bad arguments,
file exists, unreadable). A line is "LEVEL path code: message"; it never contains a value from the file, only where and why.
"""
import json
import re
from datetime import date
from pathlib import Path
from typing import Optional

from ..config import ConfigError, PRESETS, parse_config, preset, read_json, validate_config

DEFAULT_FILE = "secbase.config.json"
_NAME = re.compile(r"[a-z][a-z0-9\-]{1,40}")


def init_config(kind: str, name: Optional[str], out: str) -> tuple:
    if kind not in PRESETS:
        return 2, [f"ERROR unknown kind (choose one of: {', '.join(sorted(PRESETS))})"]
    target = Path(out)
    if name is None:
        name = target.resolve().parent.name.lower().replace("_", "-").replace(" ", "-")
        name = name if _NAME.fullmatch(name) else "my-project"
    if not _NAME.fullmatch(name):
        return 2, ["ERROR the name must be 2-41 characters: lowercase letters, digits and '-', starting with a letter"]
    if target.exists():
        return 2, [f"ERROR {target} already exists: it was not changed (delete it first if you want a fresh one)"]
    data = preset(kind, name)
    try:
        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    except OSError:
        return 2, [f"ERROR cannot write {target}"]
    problems = [i for i in validate_config(data) if i.level == "error"]
    if problems:                                              # a preset that does not validate is a bug in secbase, not in the project
        return 2, [i.render() for i in problems]
    return 0, [f"wrote {target} ({kind}, level {data['project']['level']}): every route not listed in it is refused",
               f"next: add your routes, roles and vocabulary, then run: secbase validate-config {target}"]


def validate_file(path: str, strict: bool = False, today: Optional[date] = None) -> tuple:
    try:
        data = read_json(path)
    except ConfigError as err:
        return 2, [i.render() for i in err.issues]
    issues = validate_config(data, today=today)
    lines = [i.render() for i in issues]
    errors = sum(1 for i in issues if i.level == "error")
    warnings = len(issues) - errors
    if not errors:
        try:
            parse_config(data, today=today)                  # the file must also build, not only pass the checks
        except (ConfigError, ValueError, KeyError, TypeError):
            return 1, lines + ["ERROR (file) not_buildable: the file passed the checks but could not be turned into a configuration"]
    lines.append(f"secbase validate-config: {errors} error(s), {warnings} warning(s)")
    return (1 if errors or (strict and warnings) else 0), lines
