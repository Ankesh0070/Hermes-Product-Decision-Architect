"""Keeps the rules, their manifest and the adapter copies in step.

    python tools/sync_spec.py --check                          read-only: manifest matches spec/rules, copies match spec/rules
    python tools/sync_spec.py                                  refresh the adapter copies (only when the manifest already matches)
    python tools/sync_spec.py --init                           create the manifest (version 1.0.0) when there is none
    python tools/sync_spec.py --bump minor --note "added X"    record a change: new version, manifest, changelog entry, copies

The manifest records, per rule file, the SHA-256 of the file (line endings read as LF) and a hash of every rule (its pattern, flags,
attributes and position; not its note). That is what makes the version policy enforceable:

    a rule removed, changed or moved, or a list changed ........ needs --bump major
    a rule added ................................................ needs --bump minor (or major)
    only notes, descriptions or `since` changed ................. --bump patch is enough

Exit code 0 when everything is consistent, 1 when not, 2 when the command could not run.
"""
import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "spec" / "rules"
COPIES = [ROOT / "src" / "secbase" / "rules_data"]            # the Python adapter; the JavaScript adapter adds its own folder here
MANIFEST = "MANIFEST.json"
NOT_RULES = {MANIFEST, "rules.schema.json"}
LEVELS = {"patch": 0, "minor": 1, "major": 2}


def norm(raw: bytes) -> bytes:
    return raw.replace(b"\r\n", b"\n")


def rule_files() -> list:
    return sorted(p for p in SPEC.glob("*.json") if p.name not in NOT_RULES)


def short(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def describe(path: Path) -> dict:
    raw = norm(path.read_bytes())
    data = json.loads(raw.decode("utf-8"))
    rules = {}
    for group, items in data["groups"].items():
        for item in items:
            rules[f"{group}.{item['id']}"] = short({k: v for k, v in item.items() if k not in ("note", "since")})
    return {"sha256": hashlib.sha256(raw).hexdigest(), "rules": rules, "lists": short(data.get("lists", {}))}


def classify(old: dict, new: dict) -> tuple:
    """(lowest bump that is allowed, reasons) for the change from the recorded entry of one file to its current description."""
    if old["sha256"] == new["sha256"]:
        return None, []
    reasons, level = [], "patch"
    old_ids, new_ids = list(old["rules"]), list(new["rules"])
    removed = [i for i in old_ids if i not in new_ids]
    added = [i for i in new_ids if i not in old_ids]
    changed = [i for i in old_ids if i in new_ids and old["rules"][i] != new["rules"][i]]
    if removed or changed or [i for i in old_ids if i in new_ids] != [i for i in new_ids if i in old_ids] or old["lists"] != new["lists"]:
        level = "major"
        reasons += [f"removed {i}" for i in removed] + [f"changed {i}" for i in changed]
        if old["lists"] != new["lists"]:
            reasons.append("changed lists")
        if not (removed or changed or old["lists"] != new["lists"]):
            reasons.append("reordered rules")
    if added:
        reasons += [f"added {i}" for i in added]
        if level == "patch":
            level = "minor"
    return level, reasons


def bump(version: str, level: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    return {"major": f"{major + 1}.0.0", "minor": f"{major}.{minor + 1}.0", "patch": f"{major}.{minor}.{patch + 1}"}[level]


def write_copies(files: list, manifest_bytes: bytes) -> None:
    for folder in COPIES:
        folder.mkdir(parents=True, exist_ok=True)
        wanted = {p.name for p in files} | {MANIFEST}
        for stale in folder.glob("*.json"):
            if stale.name not in wanted:
                stale.unlink()
        for p in files:
            (folder / p.name).write_bytes(norm(p.read_bytes()))
        (folder / MANIFEST).write_bytes(manifest_bytes)


def problems(files: list, manifest: dict) -> list:
    out = []
    listed = set(manifest["files"])
    for p in files:
        entry = manifest["files"].get(p.name)
        if entry is None:
            out.append(f"{p.name} is not in the manifest")
        elif entry["sha256"] != describe(p)["sha256"]:
            level, reasons = classify(entry, describe(p))
            out.append(f"{p.name} changed since the manifest was written: needs --bump {level} ({', '.join(reasons) or 'no rule change'})")
    out += [f"{name} is in the manifest but not in spec/rules" for name in sorted(listed - {p.name for p in files})]
    mbytes = norm((SPEC / MANIFEST).read_bytes())
    for folder in COPIES:
        for p in files + [SPEC / MANIFEST]:
            target = folder / p.name
            if not target.exists() or norm(target.read_bytes()) != norm(p.read_bytes()):
                out.append(f"{target.relative_to(ROOT).as_posix()} differs from spec/rules/{p.name}: run tools/sync_spec.py")
        extra = {t.name for t in folder.glob("*.json")} - {p.name for p in files} - {MANIFEST}
        out += [f"{(folder / name).relative_to(ROOT).as_posix()} has no source in spec/rules" for name in sorted(extra)]
    del mbytes
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--bump", choices=sorted(LEVELS))
    ap.add_argument("--note", default="")
    args = ap.parse_args(argv)
    files = rule_files()
    if not files:
        print("no rule files in spec/rules", file=sys.stderr)
        return 2
    mpath = SPEC / MANIFEST
    if not mpath.exists():
        if not args.init:
            print("there is no manifest: run with --init", file=sys.stderr)
            return 2
        manifest = {"schema_version": 1, "ruleset_version": "1.0.0", "files": {p.name: describe(p) for p in files}}
        data = (json.dumps(manifest, indent=1) + "\n").encode("utf-8")
        mpath.write_bytes(data)
        (SPEC / "CHANGELOG.md").write_text("# Ruleset changelog\n\nOne entry per ruleset version (see docs/RULES.md for the policy).\n\n"
                                          "## 1.0.0\n\n- First version of the ruleset: " + ", ".join(p.stem for p in files) + ".\n", encoding="utf-8", newline="\n")
        write_copies(files, data)
        print(f"manifest created: ruleset {manifest['ruleset_version']}, {len(files)} file(s)")
        return 0
    manifest = json.loads(norm(mpath.read_bytes()).decode("utf-8"))
    if args.bump:
        needed, notes = 0, []
        for p in files:
            now = describe(p)
            entry = manifest["files"].get(p.name)
            if entry is None:
                level, reasons = "minor", [f"new file {p.name}"]
            else:
                level, reasons = classify(entry, now)
            if level:
                needed = max(needed, LEVELS[level])
                notes.append(f"{p.name}: {', '.join(reasons) or 'notes only'}")
            manifest["files"][p.name] = now
        for name in [n for n in manifest["files"] if n not in {p.name for p in files}]:
            needed = LEVELS["major"]
            notes.append(f"{name}: file removed")
            del manifest["files"][name]
        if not notes:
            print("nothing changed: there is nothing to bump", file=sys.stderr)
            return 1
        if LEVELS[args.bump] < needed:
            print(f"this change needs --bump {[k for k, v in LEVELS.items() if v == needed][0]} at least:\n  " + "\n  ".join(notes), file=sys.stderr)
            return 1
        if not args.note.strip():
            print("--note is required with --bump", file=sys.stderr)
            return 2
        manifest["ruleset_version"] = bump(manifest["ruleset_version"], args.bump)
        data = (json.dumps(manifest, indent=1) + "\n").encode("utf-8")
        mpath.write_bytes(data)
        with (SPEC / "CHANGELOG.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"\n## {manifest['ruleset_version']} ({date.today().isoformat()})\n\n- {args.note.strip()}\n" + "".join(f"- {n}\n" for n in notes))
        write_copies(files, data)
        print(f"ruleset is now {manifest['ruleset_version']}")
        return 0
    found = problems(files, manifest)
    if args.check:
        for line in found:
            print("PROBLEM " + line)
        print(f"sync_spec: {len(found)} problem(s); ruleset {manifest['ruleset_version']}")
        return 1 if found else 0
    if any("changed since" in f or "not in the manifest" in f or "manifest but not" in f for f in found):
        for line in found:
            print("PROBLEM " + line, file=sys.stderr)
        return 1
    write_copies(files, norm(mpath.read_bytes()))
    print(f"copies refreshed; ruleset {manifest['ruleset_version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
