# Phase 1: the policy contract as versioned data

Status: in progress. Done: redaction (PR #13), screening (this branch). Next: output guard, leak guard and the remaining families; then corpora. This page is the implementation plan and the file structure. Delete it when Phase 1 is finished; what lasts is
[RULES.md](RULES.md).

## Goal

Move what the engine *decides with* (the secret-redaction rules, the injection-screening rules, the output-guard and leak-guard
rules, and the attack and benign corpora) out of Python source and into versioned JSON that does not belong to any language.
A second runtime (JavaScript, Phase 2) will read the same files and must give the same verdicts. The Python behaviour does not
change: every existing test, and the 165 parity tests of the application the package was extracted from, stay as they are.

## Decisions

| # | Decision |
|---|---|
| D1 | **Licence: Apache-2.0**, unmodified text in `LICENSE`, declared in `pyproject.toml`. |
| D2 | **Generic names only.** No project, customer or person is named in the engine, the spec, the rules, the corpora, the tests or the docs (only in `examples/`, and in the two tests that define what is forbidden). `tests/test_framework_neutral.py` scans the whole folder. |
| D3 | **Rules are data.** One JSON file per rule family under `spec/rules/`. The code holds no rule patterns after Phase 1. |
| D4 | **Rules are versioned.** `spec/rules/MANIFEST.json` carries the ruleset version (semantic versioning) and the SHA-256 of every rule file. A rule file cannot change without the version changing (policy in RULES.md); a runtime refuses to start with a file that does not match the manifest. |
| D5 | **One contract, separate adapters.** `spec/` is the policy contract. `src/secbase/` is the Python adapter; `javascript/` (Phase 2) will be the JavaScript adapter. They share no code, only `spec/`. Each ships a byte-identical copy of the rule files (a test and `tools/sync_spec.py --check` keep the copies equal to `spec/`). |
| D6 | **Python semantics are the reference.** Patterns are written for Python's `re`. Where JavaScript differs (`\w \d \s \b` and `$` are Unicode-aware or end-of-text-only differently), the JavaScript adapter translates; the conformance vectors decide who is right. The rules never change to suit an adapter. |
| D7 | **No literal secrets in data.** Corpus and vectors name test secrets by recipe (`spec/fakes.json`: lists of fragments joined at run time), so no file contains a key-shaped string. |
| D8 | **Nothing weakens.** No rule is removed, narrowed or reordered in Phase 1. The golden vectors are produced from the *old* code before any code is changed. |

## File structure (target)

```
baseline/
  LICENSE                          Apache-2.0
  spec/                            THE CONTRACT (language-neutral, versioned)
    README.md                      what is normative
    config.schema.json             (Phase 0)
    events.schema.json             (Phase 0)
    fakes.json                     recipes for test secrets (fragments, never a whole key)
    rules/
      MANIFEST.json                ruleset_version + sha256 of each file
      rules.schema.json            JSON Schema of the rule files
      CHANGELOG.md                 one entry per ruleset version
      redaction.json               PR A, step 1 (this branch)
      screening.json               PR A, next
      outputguard.json  leakguard.json  ...   PR A, next
    corpus/                        PR B: attack and benign texts, as recipes where they contain secrets
    conformance/
      config_cases.json            (Phase 0)
      redaction_cases.json         PR A, step 1
      screening_cases.json ...     PR A, next
  src/secbase/                     PYTHON ADAPTER
    rules/                         loader: reads, verifies against the manifest, expands templates, compiles
    rules_data/                    byte-identical copy of spec/rules (generated, checked)
    core/redaction.py ...          keep their logic; the patterns come from the loader
  javascript/                      JAVASCRIPT ADAPTER (Phase 2; separate package, same spec)
  tools/
    sync_spec.py                   copy spec/rules to the adapters, refresh the manifest (needs --bump when content changed)
    extract_rules.py               one-off: builds the JSON from the old code (kept for the record)
  tests/
    test_rules_*.py                schema, manifest, portability lint, loader, equivalence, vectors
  docs/RULES.md                    format, versioning, how to change a rule
```

## Rule file format (summary; full text in RULES.md)

A file has `schema_version`, `name`, and `groups`; a group is an ordered list of **rules** and **templates**.
A rule has `id` (never reused), `pattern`, `flags` (`i`, `s`, `m` only), `attrs` (what the family needs, e.g. `replacement`,
`business_safe`), `since` (ruleset version that added it) and `note`. A template builds rules from the project's vocabulary (a
`Profile` list such as the project's key prefixes): `expand.mode` is `each` (one rule per item) or `alternation` (one rule,
items joined by `|`). Order is meaning: rules run in the order written.

## Versioning

* MAJOR: a rule is removed, narrowed, reordered, or its replacement changes (a verdict can get weaker or different).
* MINOR: a rule or a group is added (verdicts only get stricter).
* PATCH: notes and metadata only; no pattern, flag, attribute or order changes.
`tools/sync_spec.py --bump {major,minor,patch} --note "..."` is the only way to change the manifest; it writes the changelog entry.

## Work breakdown

**PR A: rules as data** (risky part, reviewed on its own)
1. Foundations: branch, licence, name sweep, this plan. *(done)*
2. Rule schema, manifest, `sync_spec.py`, loader, `RULES.md`.
3. Golden vectors for redaction produced from the **old** code; then `redaction.json`, proven equal to the old compiled patterns (pattern text, flags, replacement, order), then the code switched over. *(first vertical slice)*
4. The same three steps for screening, output guard, leak guard and the remaining families, one commit each.
5. Mutation checks for the loader (rule dropped, flag ignored, manifest not checked, template ignored) and for each moved family.

**PR B: corpora and conformance**: attack and benign corpora to `spec/corpus/`, vectors for every family, `fakes.json`.

## Gates for every commit

Baseline suite on Python 3.10 to 3.14; the parity tests of the source application (untouched) and its full suite, run outside this folder; mutation checks (all
detected); `check_repo_hygiene.py`; `secbase check baseline --strict`; install from the git commit in a clean venv; `sync_spec.py
--check`. Nothing is pushed, no PR is opened and nothing is merged without explicit approval.

## Risks

* **Verdict drift while moving**: answered by golden vectors made from the old code, by pattern/flag/replacement equality against
  the old compiled objects, and by the unchanged parity tests.
* **Regex dialects**: Python `\w`, `\d`, `\s`, `\b` are Unicode-aware; JavaScript's are ASCII. `$` also differs. The lint forbids
  syntax that cannot be translated (`(?P<`, `\A`, `\Z`, inline flags, atomic groups, possessive quantifiers, verbose mode); the
  translation itself is Phase 2 and is judged by the vectors.
* **Unicode versions** differ between runtimes; the vectors pin the behaviour we depend on.
* **Detection stays heuristic.** Moving rules into JSON makes them portable and reviewable; it does not make them better.
