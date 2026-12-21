"""Mutation checks: switch one defence off at a time and confirm the package's own tests notice.

A test suite that passes proves little if it would also pass with the defence removed. This script removes one defence at a
time (a line is changed in `src/secbase`), runs the tests that should notice, and expects them to FAIL. A mutation that is not
noticed ("SURVIVED") is a hole in the tests, not a pass.

    cd baseline
    python tools/mutation_check.py            # all
    python tools/mutation_check.py M27 M28    # some

SAFETY: it edits files under src/secbase in place and restores each one in a `finally` block, then compares hashes. Run it on a
clean checkout, with nothing else running tests, and do not interrupt it with kill -9. If it is interrupted, `git checkout
src` restores the sources. It is a development tool: it is not run by CI and not shipped in the wheel.
"""
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "secbase"

SHIELD = ["tests/test_shield.py", "tests/test_contract.py"]
CHAT = ["tests/test_chat_pipeline.py"]
RAG_ANS = ["tests/test_rag_answer.py"]
RET = ["tests/test_rag_retrieval.py", "tests/test_contract.py"]
ING = ["tests/test_rag_ingest.py", "tests/test_contract.py"]
TOOLS = ["tests/test_outputguard_tools.py"]
SCREEN = ["tests/test_screening.py"]
RED = ["tests/test_profile_redaction.py"]
CONFIG = ["tests/test_config.py", "tests/test_config_overrides.py"]
GUARD = ["tests/test_guard.py"]
RULES = ["tests/test_rules.py", "tests/test_redaction_vectors.py"]
SCREENV = ["tests/test_screening.py", "tests/test_screening_vectors.py"]

M = [
    # ---- HTTP shield
    ("M01 unlisted route is served", "http/asgi.py", "            elif permission is None:                                        # a route nobody wrote a rule for: fail closed", "            elif False:                                        # mutated", SHIELD),
    ("M02 authorisation skipped", "http/asgi.py", "            elif not self.authorize(principal, permission):", "            elif False:", SHIELD),
    ("M03 credential in a body accepted", "http/asgi.py", "        if refused:\n            self.log.record(events.SECRET_REFUSED,", "        if False:\n            self.log.record(events.SECRET_REFUSED,", SHIELD),
    ("M04 egress redaction off", "http/asgi.py", "            clean = redaction.redact_obj(data, profile=profile)", "            clean = data", SHIELD),
    ("M05 one huge field can spend more than the scan budget", "http/asgi.py", "            head = text[:budget]", "            head = text", SHIELD),
    ("M06 unknown paths not counted as probing", "http/asgi.py", "        self._spend_probe(pid, cid, \"unknown_path\")", "        pass", SHIELD),
    ("M07 authentication failures not counted", "http/asgi.py", "self._count_auth_failure(scope)                            # per client address", "pass                            # per client address", SHIELD),
    ("M08 instruction-like input costs nothing", "http/asgi.py", "                self._spend_probe(pid, cid, \"instruction_like\")", "                pass", SHIELD),
    ("M09 body size limit not enforced", "http/asgi.py", "            if size > self.max_body:", "            if False:", SHIELD),
    ("M10 per-principal rate limit never limits", "core/ratelimit.py", "        if bucket[0] >= 1.0:", "        if True:", SHIELD + ["tests/test_outputguard_tools.py"]),
    # ---- screening and envelope
    ("M11 long text screened in the first window only", "core/screening.py", "        if start + MAX_SCAN_CHARS >= limit:", "        if True:", SCREEN),
    ("M12 data block not escaped", "core/envelope.py", 'body = body.replace("<", "\\\\u003c").replace(">", "\\\\u003e").replace("&", "\\\\u0026")', "body = body", SCREEN + CHAT),
    ("M13 data block marker is fixed", "core/envelope.py", "    nonce = nonce or secrets.token_hex(8)", '    nonce = nonce or "0000"', SCREEN + CHAT),
    # ---- chat pipeline and output guard
    ("M14 output guard bypassed in the pipeline", "pipeline.py", "            clean, notes = self.guard.inspect(text)", "            clean, notes = text, []", CHAT + RAG_ANS),
    ("M15 hostile message reaches the model", "pipeline.py", "        text = screening.WITHHELD if found.instruction_like or found.incomplete else screening.strip_invisible(message)", "        text = screening.strip_invisible(message)", CHAT),
    ("M16 hostile history reaches the model", "pipeline.py", "        turns.append({\"role\": role, \"text\": screening.WITHHELD if found.instruction_like else screening.strip_invisible(text)})", "        turns.append({\"role\": role, \"text\": screening.strip_invisible(text)})", CHAT),
    ("M17 prompt copies tolerated", "core/outputguard.py", "SHINGLE_HITS = 2", "SHINGLE_HITS = 99", TOOLS + CHAT),
    ("M18 secrets in answers tolerated", "core/outputguard.py", "            if redaction.contains_secret(text, business_text=True, profile=profile):", "            if False:", TOOLS + CHAT),
    ("M19 internal details in answers tolerated", "core/outputguard.py", "            if any(rule.search(text) for _name, rule in rules):", "            if False:", TOOLS + CHAT),
    # ---- tools
    ("M20 tool permission not checked", "core/tools.py", "        if principal is None or not self.authorize(principal, tool.permission):", "        if principal is None:", TOOLS),
    ("M21 unknown tool arguments accepted", "core/tools.py", "        if extra:\n            raise self._deny(\"unknown_argument\"", "        if False:\n            raise self._deny(\"unknown_argument\"", TOOLS),
    ("M22 tool results not screened", "core/tools.py", "        if found.instruction_like or found.incomplete:", "        if False:", TOOLS),
    ("M23 tool handler does not get the caller", "core/tools.py", "raw = tool.handler(principal, **clean) if tool.with_principal else tool.handler(**clean)", "raw = tool.handler(**clean)", TOOLS),
    ("M24 model request carries any argument", "core/tools.py", "    if extra:\n        raise RequestPolicyViolation(\"model request has arguments", "    if False:\n        raise RequestPolicyViolation(\"model request has arguments", TOOLS),
    ("M25 paths not confined", "core/tools.py", "    if target != base and base not in target.parents:", "    if False:", TOOLS),
    ("M26 url host list ignored", "core/tools.py", "    if host not in {h.lower() for h in hosts}:", "    if False:", TOOLS),
    # ---- retrieval
    ("M27 tenant filter not sent to the store", "rag/retrieval.py", '        server_filters = {**user_filters, "tenant_id": caller.tenant_id}', "        server_filters = {**user_filters}", RET),
    ("M28 second check of results off", "rag/retrieval.py", "            if not may_read(chunk, caller):", "            if False:", RET),
    ("M29 caller-supplied filter keys accepted", "rag/retrieval.py", "        if extra:\n            raise self._deny(caller, \"filter_key\"", "        if False:\n            raise self._deny(caller, \"filter_key\"", RET),
    ("M30 quarantined chunks served", "rag/retrieval.py", "    if chunk.quarantined or chunk.tenant_id != caller.tenant_id:", "    if chunk.tenant_id != caller.tenant_id:", RET),
    ("M31 ACL ignored", "rag/retrieval.py", "    return not chunk.acl or caller.id in chunk.acl or bool(set(chunk.acl) & set(caller.groups))", "    return True", RET),
    ("M32 backend errors escape with the store's text", "rag/retrieval.py", "        except Exception:                                                              # noqa: BLE001 - the store's error text is not for the caller", "        except KeyboardInterrupt:", RET),
    ("M33 cache key without the tenant", "rag/retrieval.py", "        return (caller.tenant_id, caller.id, tuple(sorted(caller.groups)), query, tuple(sorted((filters or {}).items())))", "        return (query, tuple(sorted((filters or {}).items())))", RET),
    # ---- ingestion
    ("M34 raw text not screened before cleaning", "rag/ingest.py", "    whole_categories = set(whole.categories) | set(raw_found.categories)", "    whole_categories = set(whole.categories)", ING),
    ("M35 hidden HTML text reaches the index", "rag/ingest.py", "        (self.hidden if self._is_hidden() else self.visible).append(data)", "        self.visible.append(data)", ING),
    ("M36 PDF with active content accepted", "rag/ingest.py", "        if pdf_active_content(data):", "        if False:", ING),
    ("M37 hidden instruction in a curated document tolerated", "rag/ingest.py", "    doc_quarantine = bool(hidden_found and _instruction_like(hidden_found.categories) and policy.quarantine_on_hidden_instruction)", "    doc_quarantine = False", ING),
    # ---- answers
    ("M38 answers need no citation", "rag/citations.py", "    ok = (bool(cited) or not require_citations) and unsupported == 0", "    ok = unsupported == 0", RAG_ANS),
    ("M39 invented citation ids kept", "rag/citations.py", "        if cid in by_id:", "        if True:", RAG_ANS),
    ("M40 fabricated quotes pass", "rag/citations.py", "        if len(quote.split()) >= min_quote_words and quote not in supported_text:", "        if False:", RAG_ANS),
    ("M41 leak guard off", "pipeline.py", "        if leaks and self.strict_leaks:", "        if False:", RAG_ANS + ["tests/test_contract.py"]),
    # ---- redaction, profile, events
    ("M42 provider keys not redacted", "core/redaction.py", "def redact_secrets(text: str, *, business_text: bool = False, profile: Profile = DEFAULT) -> str:", "def redact_secrets(text: str, *, business_text: bool = False, profile: Profile = DEFAULT) -> str:\n    return text", RED + SHIELD),
    ("M43 event fields not scrubbed", "core/events.py", "scrub_fields(detail, self.profile))", "detail)", RED + SHIELD + TOOLS),
    ("M44 profile accepts any shape", "profile.py", "                if not shape.fullmatch(value):", "                if False:", RED),
    ("M45 profile accepts non-positive limits", "profile.py", "        if self.default_field_limit < 1 or", "        if False and self.default_field_limit < 1 or", RED),
    # ---- configuration and Guard
    ("M46 unknown configuration keys accepted", "config/validate.py", "            if key not in allowed:", "            if False:", CONFIG),
    ("M47 a weaker setting needs no override", "config/validate.py", "        if override_id not in declared:", "        if False:", CONFIG),
    ("M48 expired overrides accepted", "config/validate.py", "            if expires < today:", "            if False:", CONFIG),
    ("M49 duplicate keys in the file accepted", "config/model.py", "        if key in seen:", "        if False:", CONFIG),
    ("M50 every caller has every role", "guard.py", "            return have >= self._rank[role]", "            return True", GUARD),
    ("M51 body limit of the file ignored", "guard.py", "max_body_bytes=lim.body_bytes,", "max_body_bytes=10**9,", GUARD),
    ("M52 an override that expired after the check still starts", "guard.py", "        if expired:", "        if False:", GUARD),
    ("M53 external rate store without a shared limiter allowed", "guard.py", '        if config.rate_store == "external" and limiter is None:', "        if False:", GUARD),
    ("M54 active overrides not recorded at start", "guard.py", "            self.log.record(events.OVERRIDE_ACTIVE,", "            (lambda *a, **k: None)(events.OVERRIDE_ACTIVE,", GUARD),
    ("M55 tool rate limit of the file ignored", "guard.py", "spec.per_minute, spec.with_principal", "0, spec.with_principal", GUARD),
    ("M56 citation setting of the file ignored", "guard.py", '"require_citations": self.config.require_citations', '"require_citations": True', GUARD),
    ("M57 an empty shared limiter replaced by a private one", "http/asgi.py", "self.limiter = limiter if limiter is not None else InMemoryRateLimiter()", "self.limiter = limiter or InMemoryRateLimiter()", GUARD),
    # ---- rules as data
    ("M58 a rule file that does not match the manifest is accepted", "rules/__init__.py", '    _check(hashlib.sha256(_normalised(raw)).hexdigest() == entry.get("sha256"),', '    _check(True or hashlib.sha256(_normalised(raw)).hexdigest() == entry.get("sha256"),', RULES),
    ("M59 flags of a rule ignored", "rules/__init__.py", "        bits |= FLAG_BITS[f]", "        pass", RULES),
    ("M60 a template gives no rule per item", "rules/__init__.py", "            for value in values:", "            for value in values[:0]:", RULES),
    ("M61 a vocabulary item is not escaped in an each template", "rules/__init__.py", 'item.pattern.replace("{item}", re.escape(value))', 'item.pattern.replace("{item}", value)', RULES),
    ("M62 vocabulary items are not escaped in an alternation", "rules/__init__.py", '"|".join(re.escape(v) + item.item_suffix for v in values)', '"|".join(v + item.item_suffix for v in values)', RULES),
    ("M63 a repeated rule id is accepted", "rules/__init__.py", '            _check(item.id not in seen, f"{name}: id {item.id!r} is used twice")', '            _check(True, f"{name}: id {item.id!r} is used twice")', RULES),
    ("M64 most of the secret hints dropped", "core/redaction.py", '_BASE_HINTS = _FILE.lists["hints"]', '_BASE_HINTS = _FILE.lists["hints"][:3]', RULES + RED),
    ("M65 secret rules run in reverse order", "core/redaction.py", '    return _as_rules(_rules.expand(_FILE.groups["secret"], profile))', '    return _as_rules(_rules.expand(_FILE.groups["secret"], profile))[::-1]', RULES + RED),
    ("M66 internal rules of the project not added", "core/redaction.py", '    return _as_rules(_rules.expand(_FILE.groups["internal"], profile))', '    return _as_rules(_rules.static(_FILE.groups["internal"]))', RULES + RED),
    ("M67 the override rules are not read", "core/screening.py", '((OVERRIDE, "override"), (EXTRACTION, "extraction")', '((EXTRACTION, "extraction")', SCREENV),
    ("M68 the extraction rules are read from the wrong group", "core/screening.py", '(EXTRACTION, "extraction")', '(EXTRACTION, "forgery")', SCREENV),
    ("M69 the project's own screening rules are not added", "core/screening.py", "tuple(c.pattern for c in _rules.expand(groups[name], profile))", "tuple(c.pattern for c in _rules.static(groups[name]))", SCREENV),
    ("M70 look-alike letters are not folded", "core/screening.py", '_LOOKALIKES = _table("lookalikes")', "_LOOKALIKES = str.maketrans({})", SCREENV),
    ("M71 leet spellings are not folded", "core/screening.py", '_LEET = _table("leet")', "_LEET = str.maketrans({})", SCREENV),
    ("M72 the invisible-run detector is the tag-character one", "core/screening.py", '_INVISIBLE_RUN = _DETECTORS["invisible_run"]', '_INVISIBLE_RUN = _DETECTORS["tag_chars"]', SCREENV),
    ("M73 active markup is not looked for", "core/screening.py", '_ACTIVE = [c.pattern for c in _rules.static(_FILE.groups["active_markup"])]', "_ACTIVE = []", SCREENV),
]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    only = set(sys.argv[1:])
    files = sorted({SRC / m[1] for m in M})
    before = {f: digest(f) for f in files}
    results = []
    for label, rel, old, new, tests in M:
        if only and label.split()[0] not in only:
            continue
        path = SRC / rel
        original = path.read_bytes()
        text = original.decode("utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"                  # a Windows checkout has CRLF: the patterns are written with LF
        old, new = old.replace("\n", eol), new.replace("\n", eol)
        if text.count(old) != 1:
            print(f"{label}: SKIPPED (pattern occurs {text.count(old)} times)", flush=True)
            results.append((label, "SKIPPED"))
            continue
        try:
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            proc = subprocess.run([sys.executable, "-m", "pytest", *tests, "-q", "-x", "--no-header", "-p", "no:cacheprovider"],
                                  cwd=ROOT, capture_output=True, text=True, timeout=900)
            tail = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1:]
            verdict = "BITES" if proc.returncode != 0 else "SURVIVED  <<<<<<"
            print(f"{label}: {verdict} | {tail}", flush=True)
            results.append((label, verdict.split()[0]))
        finally:
            path.write_bytes(original)
    after = {f: digest(f) for f in files}
    print("restored byte-for-byte:", before == after, flush=True)
    counts = {}
    for _l, v in results:
        counts[v] = counts.get(v, 0) + 1
    print("summary:", counts, flush=True)


main()
