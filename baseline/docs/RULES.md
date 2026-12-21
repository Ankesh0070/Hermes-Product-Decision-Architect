# Rules as data

What the engine decides with lives in versioned JSON files, not in code. The files are the **policy contract**: any adapter
(Python today, JavaScript later) reads the same files and must give the same verdicts. The adapters share no code, only these files
and the conformance vectors.

| Where | What |
|---|---|
| `spec/rules/*.json` | the rules, one file per family (today: `redaction`, `screening`) |
| `spec/rules/rules.schema.json` | JSON Schema of a rule file |
| `spec/rules/MANIFEST.json` | the ruleset version, and the SHA-256 and rule hashes of each file |
| `spec/rules/CHANGELOG.md` | one entry per ruleset version |
| `spec/fakes.json` | recipes for test secrets (fragments joined at run time; no file holds a whole key) |
| `spec/conformance/*_cases.json` | golden cases: input, profile and the expected output of every operation |
| `src/secbase/rules_data/` | the Python adapter's copy of `spec/rules` (generated; a test and `tools/sync_spec.py --check` keep it identical) |

## A rule file

```json
{
 "schema_version": 1,
 "name": "redaction",
 "groups": { "secret": [ {rule}, {template}, ... ], "internal": [ ... ] },
 "lists":  { "hints": ["sk-", "bearer", ...] }
}
```

* A **group** is an ordered list. **Order is part of the meaning**: rules run in the order written, and moving one is a MAJOR change.
* A **rule** has `id` (lower case, digits, `_`; unique in the file; never reused), `pattern`, optional `flags` (some of `i`, `s`, `m`),
  `attrs` (what the family needs: for redaction, `replacement` and `business_safe`), `since` (the ruleset version that added it) and a `note`.
* A **template** is a rule that depends on the project's vocabulary (its `Profile`): `expand.list` names the list
  (`key_prefixes`, `internal_env_prefixes`, `internal_module_prefixes`, ...) and `expand.mode` is
  * `each`: one rule per item; `{item}` in the pattern is the item, escaped, and `{raw}` in an attribute is the item as written;
  * `alternation`: one rule with `{items}` replaced by the escaped items (each followed by `item_suffix`) joined with `|`. With an empty
    list the rule is `pattern_empty` when given, otherwise there is no rule.
* A pattern is written in full. There is no mini-language and no inheritance: what you read is what runs.

## Patterns: the portable subset

Python's `re` is the reference. A pattern must also be translatable to JavaScript by a mechanical rewrite. The lint in
`tests/test_rules.py` refuses what cannot be: named groups `(?P<...>)`, `\A`, `\Z`, inline flags (use the `flags` field), atomic
groups, possessive quantifiers, comment and conditional groups. Two differences are for the JavaScript adapter to translate, and
the conformance vectors decide whether it did:

* `\w`, `\d`, `\s`, `\b` are Unicode-aware in Python and ASCII in JavaScript: the adapter rewrites them to Unicode classes.
* `$` and `\Z`: the rules use neither.

Rules never change to suit one adapter.

## Versioning

The ruleset has one version (`MAJOR.MINOR.PATCH`) in `MANIFEST.json`.

| Change | Bump |
|---|---|
| a rule removed, its pattern, flags, attributes or position changed, a list changed | **MAJOR** (a verdict can get weaker or different) |
| a rule or group added | **MINOR** (verdicts only get stricter) |
| notes or `since` only | **PATCH** |

The manifest records the SHA-256 of each file and a hash of each rule. `tools/sync_spec.py --check` fails when a file differs from the
manifest and says which bump the difference needs; `--bump LEVEL --note "..."` is the only way to record a change, refuses a level that
is too small, writes the changelog entry and refreshes the copies. At run time the loader refuses a file that does not match the
manifest, so a rule cannot change without the version changing.

## Changing a rule

1. Edit `spec/rules/<family>.json`.
2. Add or update golden cases in `spec/conformance/` for the behaviour you changed (inputs name test secrets as `{{fake:NAME}}`; add a recipe to `spec/fakes.json` if you need a new one).
3. `python tools/sync_spec.py --bump <level> --note "why"`.
4. Run the suite. A mutation that drops or weakens your rule must be caught by a case: add one if it is not.

## What is data, and what is not yet

`redaction.json` holds every secret and internal-detail rule and the hint list. `screening.json` holds every instruction-like rule (override, extraction, role change, forged boundary, active markup), the detectors the normalisation and decoding use (hidden-character runs, base64 and hex runs, escapes, HTML comments) and the two folding tables (`lookalikes`, `leet`, as `from>to` pairs).

Still in code, and covered by the golden cases (`spec/conformance/*_cases.json`) rather than by data: the scan constants (window 20,000, overlap 1,000, budget 200,000, at most 40 variants), the algorithms (NFKC and invisible-character stripping, the decoders, the window loop), and the output guard, leak guard and RAG rules, which are the next families.

## What this does not do

Moving rules into data makes them portable, reviewable and versioned. It does not make detection better: the rules are heuristics
and the limits stated in `docs/THREAT_MODEL.md` apply unchanged.
