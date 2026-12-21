"""`python -m secbase ...` and the `secbase` command.

    secbase check <folder> [--key-prefix P] [--only NAME] [--strict]     repository checks (secrets, hygiene, risky code)
    secbase init --kind <kind> [--name N] [--out FILE]                   write a starting configuration
    secbase validate-config FILE [--strict]                              check a configuration file

Anything that is not one of the configuration commands goes to the original `check` command, unchanged.
"""
import argparse
import sys
from typing import Optional

from .cli import check
from .cli.config_cmd import DEFAULT_FILE, init_config, validate_file
from .config import PRESETS

CONFIG_COMMANDS = ("init", "validate-config")


def main(argv: Optional[list] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in CONFIG_COMMANDS:
        return check.main(args)
    parser = argparse.ArgumentParser(prog="secbase", description="secbase configuration commands")
    sub = parser.add_subparsers(dest="command")
    init = sub.add_parser("init", help="write a starting configuration for a kind of project")
    init.add_argument("--kind", required=True, choices=sorted(PRESETS))
    init.add_argument("--name", default=None)
    init.add_argument("--out", default=DEFAULT_FILE)
    val = sub.add_parser("validate-config", help="check a configuration file")
    val.add_argument("path")
    val.add_argument("--strict", action="store_true", help="warnings also fail")
    try:
        ns = parser.parse_args(args)
    except SystemExit as exit_:
        return int(exit_.code or 0)
    code, lines = init_config(ns.kind, ns.name, ns.out) if ns.command == "init" else validate_file(ns.path, ns.strict)
    for line in lines:
        print(line, file=sys.stderr if code == 2 else sys.stdout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
