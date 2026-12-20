"""Create and check API keys.

    python -m app.hardening.keytool new --id alice --role approver --actor "Alice Sharma" [--expires 2027-06-30]
    python -m app.hardening.keytool check path/to/keys.json

`new` prints the key ONCE (put it in your secret manager) and the JSON entry to add to the server's key file.
The entry holds only the SHA-256 digest: the server never stores the key itself.
"""
import argparse
import json
import sys

from .auth import KeyStore, generate_key, hash_key
from .policy import ROLES
from .settings import ConfigError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.hardening.keytool", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    new = sub.add_parser("new", help="generate a key and its key-file entry")
    new.add_argument("--id", required=True, help="short stable identifier, e.g. alice-approver")
    new.add_argument("--role", required=True, choices=ROLES)
    new.add_argument("--actor", help="name this key may use as approver/author/reviewer (default: the id)")
    new.add_argument("--expires", help="ISO date or datetime after which the key stops working")
    check = sub.add_parser("check", help="validate a key file")
    check.add_argument("file")
    args = parser.parse_args(argv)

    if args.cmd == "new":
        key = generate_key()
        entry = {"id": args.id, "actor": args.actor or args.id, "role": args.role, "sha256": hash_key(key)}
        if args.expires:
            entry["expires_at"] = args.expires
        try:
            KeyStore.from_json(json.dumps([entry]))          # same validation the server applies
        except ConfigError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"API key (shown once, keep it in a secret manager): {key}")
        print("Add this entry to the key file (HERMES_API_KEYS_FILE):")
        print(json.dumps(entry, indent=2))
        return 0

    try:
        store = KeyStore.from_file(args.file)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"ok: {len(store)} key(s)")
    for k in store.keys:
        print(f"  {k.id}  role={k.role}  actor={k.actor!r}  expires={k.expires_at.isoformat() if k.expires_at else 'never'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
