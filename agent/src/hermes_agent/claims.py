"""What the final answer says, checked against what the run did. Plain data and fixed rules: no I/O, no model call, no tool call.

docs/SELF_VERIFICATION_V3_DESIGN.md is the design; this is its step V3a, and what V3b adds (docs/V3B_ENFORCE_DESIGN.md). The
reply is typed parts, and the answer is built from them: there is no text beside the parts that goes unread. Nothing here acts:
in `enforce` it is the loop that refuses a reply this finds fault with.

  * `action` - the model only points at a call; the sentence is written here, from the records. It is about the write, not the
    attempt: every call that asked for the same thing is read together, and anything open makes it "not known".
  * `observed` - the model's sentence, held to its evidence: usable, current, whole, and holding each value it states.
  * `derived`, `unverified` - the model's words, never taken as backed.

Strict rule (D11): a sentence the model wrote is never `supported`, however well its values are found, so a run with one is never
`verified`. Only sentences written here from a confirmed record, or an honest "not done" or "not known", are.

The records made here hold part numbers and fixed words: no text, value, argument or result.
"""
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from secbase.core import redaction, screening
from secbase.core.outputguard import clean_text

from .contracts import ProbeOutcome, Verdict, bounded
from .execution import CallState
from .plan import PlanError, parse_document
from .unambiguous import _mixed_word
from .verify import ClaimsState, PartState, Wording, _doubt

MAX_EVIDENCE = 8                         # evidence ids, and values, of one part
MAX_VALUE_CHARS = 200
MAX_PHRASE_CHARS = 200
MAX_LINES = 20                           # the server's own lines in one answer of `enforce`; the rest are only counted
_KEYS = {"observed": {"kind", "text", "evidence", "values"}, "action": {"kind", "evidence", "text"},
         "derived": {"kind", "text", "evidence", "values"}, "unverified": {"kind", "text"}}

# Words that announce an action, a check, or the server's own verdict. English only; an application adds its own (Wording).
ACTION_WORDS = frozenset(
    "done saved sent created updated deleted removed completed fixed paid added changed cancelled canceled moved uploaded written "
    "stored deployed merged published installed executed finished success successful successfully submitted booked transferred "
    "applied registered configured complete succeeded worked wrote".split())
CHECK_WORDS = frozenset("checked confirmed tested reviewed looked inspected validated examined".split())
SERVER_WORDS = frozenset({"verified"})

_CONTRADICTING = ("unknown_evidence", "evidence_unusable", "value_not_found", "wrong_call")
_SIGNS = "+-\u2212"
_NUMBER = re.compile(r"[+\-\u2212]?\d+(?:[.,:/\-]\d+)*")


class WriteOutcome:
    CONFIRMED = "confirmed"              # checked: by `validate`, or by a probe after an unknown outcome
    REPORTED = "reported"                # the tool said so and nothing checked it
    NOT_DONE = "not_done"
    NOT_KNOWN = "not_known"


# what is not known first: the limit on the server's lines must never drop it for something that is settled
_ORDER = (WriteOutcome.NOT_KNOWN, WriteOutcome.NOT_DONE, WriteOutcome.REPORTED, WriteOutcome.CONFIRMED)


@dataclass(frozen=True)
class Part:
    kind: str
    text: str = ""
    evidence: tuple = ()
    values: tuple = ()
    has_text: bool = False               # an action part that came with words of its own


@dataclass(frozen=True)
class Notice:
    """One thing the application should tell its user whatever the answer says."""
    subject: str                         # call | step
    n: int                               # the call's number, or the step's position
    tool: str
    outcome: str                         # a WriteOutcome, or the status of a plan step
    text: str                            # the server's sentence


@dataclass(frozen=True)
class Review:
    text: str                            # the answer built from the parts; the model's own reply when it was not the shape
    state: str                           # ClaimsState
    checks: tuple = ()                   # (part number, verdict, code)
    named: frozenset = frozenset()       # signatures of the writes an action part spoke of; never leaves the run
    writes: Optional[Mapping] = None     # what `writes` gave, so that the notices say the same; never leaves the run


def unchecked(reply: str) -> Review:
    """What is kept when the checks themselves broke: nothing passed."""
    return Review(reply, ClaimsState.UNCHECKED, ((0, Verdict.INCONCLUSIVE, "check_error"),))


# ------------------------------------------------------------------------------------------------ reading the reply
def _strings(value, most: int, length: int) -> Optional[tuple]:
    if not isinstance(value, list) or len(value) > most:
        return None
    if not all(isinstance(v, str) and v.strip() and len(v) <= length for v in value):
        return None
    return tuple(value)


def parse_reply(reply: str, max_chars: int, max_parts: int) -> Optional[tuple]:
    """The parts of the one JSON object the reply has to be, or None. Read as strictly as a plan is."""
    try:
        document = parse_document(reply, max_chars)
    except PlanError:
        return None
    if not isinstance(document, dict) or set(document) != {"version", "parts"}:
        return None
    version, parts = document["version"], document["parts"]
    if type(version) is not int or version != 1 or not isinstance(parts, list) or len(parts) > max_parts:
        return None
    out = []
    for raw in parts:
        if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str) or raw["kind"] not in _KEYS:
            return None
        kind = raw["kind"]
        if not set(raw) <= _KEYS[kind]:
            return None
        text = raw.get("text", "")
        if kind != "action" and not (isinstance(text, str) and text.strip()):
            return None
        evidence = _strings(raw.get("evidence", []), MAX_EVIDENCE, MAX_VALUE_CHARS)
        values = _strings(raw.get("values", []), MAX_EVIDENCE, MAX_VALUE_CHARS)
        if evidence is None or values is None:
            return None
        out.append(Part(kind, "" if kind == "action" else text, evidence, values, kind == "action" and "text" in raw))
    return tuple(out)


# ------------------------------------------------------------------------------------------------ matching
def _norm(text: str, form: str = "NFC") -> str:
    return " ".join(unicodedata.normalize(form, clean_text(text)[0]).split()).casefold()


def _plain(text: str) -> str:
    """`text` as a word list should read it: no format characters, and no marks drawn on plain Latin letters. Other alphabets
    keep their marks, which are part of their words."""
    out: list = []
    for ch in unicodedata.normalize("NFKD", clean_text(text)[0]):
        category = unicodedata.category(ch)
        if category == "Cf" or (category in ("Mn", "Me") and out and out[-1].isascii() and out[-1].isalpha()):
            continue
        out.append(ch)
    return " ".join(unicodedata.normalize("NFKC", "".join(out)).split()).casefold()


def _part_of_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_" or unicodedata.category(ch)[0] == "M"


def _whole(text: str, start: int, end: int) -> bool:
    """Is text[start:end] a token of its own, and not a piece of a longer word or number?"""
    before = text[start - 1] if start else ""
    after = text[end] if end < len(text) else ""
    first, last = text[start], text[end - 1]
    if before and _part_of_word(first) and _part_of_word(before):
        return False
    if after and _part_of_word(last) and _part_of_word(after):
        return False
    if first.isdigit() and before:
        earlier = text[start - 2] if start >= 2 else " "
        if before in _SIGNS:
            return False
        if before in ".,:/" and earlier.isdigit():
            return False
        if before == "." and not earlier.isalpha():                  # ".5" is not "5"; "No.5" is
            return False
    if last.isdigit() and after and after in ".,:/-" and end + 1 < len(text) and text[end + 1].isdigit():
        return False
    return True


def holds(haystack: str, needle: str) -> bool:
    """Does `haystack` hold `needle` as a whole token? Both are already normalised."""
    start = haystack.find(needle) if needle else -1
    while start >= 0:
        if _whole(haystack, start, start + len(needle)):
            return True
        start = haystack.find(needle, start + 1)
    return False


def _has_word(folded: str, word: str) -> bool:
    return re.search(r"(?<![^\W\d_])" + re.escape(word) + r"(?![^\W\d_])", folded) is not None


def _announced(text: str, wording: Wording) -> tuple:
    """(action words, check words, server words) found in a sentence the model wrote."""
    folded = _plain(text)
    action = ACTION_WORDS | {_plain(w) for w in wording.extra_action_words}
    check = CHECK_WORDS | {_plain(w) for w in wording.extra_check_words}
    return tuple({w for w in words if _has_word(folded, w)} for words in (action, check, SERVER_WORDS))


# ------------------------------------------------------------------------------------------------ what the records say
def phrase(tool: str, contract, signature: str, clock: Callable[[], float], limit: float, profile) -> str:
    """What a call did, in the application's words: `describe` cleaned, redacted and screened, else the tool's name."""
    if contract is None or contract.describe is None:
        return tool
    ran, value = bounded(contract.describe, clock, limit, json.loads(signature.split("\x00", 1)[1]))
    if not ran or type(value) is not str:
        return tool
    clean = " ".join(clean_text(value)[0].split())
    clean = redaction.redact_secrets(clean, business_text=True, profile=profile)
    found = screening.screen(clean, profile)
    if not clean or len(clean) > MAX_PHRASE_CHARS or found.instruction_like or found.incomplete:
        return tool
    return clean


def writes(records: tuple, signatures: tuple, notes: tuple, effectful: Callable[[str], bool],
           what: Callable[[str, str], str]) -> dict:
    """signature -> (outcome, phrase, record of the last attempt) for each thing a tool with effects was asked to do."""
    groups: dict = {}
    for record, signature, note in zip(records, signatures, notes):
        if record.tool != "(unknown)" and effectful(record.tool):
            groups.setdefault(signature, []).append((record, note))
    out: dict = {}
    for signature, calls in groups.items():
        if any((r.state == CallState.UNKNOWN and n.probe != ProbeOutcome.CONFIRMED_DONE) or _doubt(r, n)[0] for r, n in calls):
            outcome = WriteOutcome.NOT_KNOWN
        elif any(r.state == CallState.UNKNOWN or (r.state == CallState.DONE and n.valid == Verdict.PASSED) for r, n in calls):
            outcome = WriteOutcome.CONFIRMED
        elif any(r.state == CallState.DONE for r, _n in calls):
            outcome = WriteOutcome.REPORTED
        else:
            outcome = WriteOutcome.NOT_DONE
        last = calls[-1][0]
        out[signature] = (outcome, what(last.tool, signature), last)
    return _apart(out)


def _apart(rows: Mapping) -> dict:
    """Two different writes that would be described alike are told apart by the call: "done" must not read as being about both."""
    said_by = [said for _o, said, _r in rows.values()]
    return {signature: (outcome, f"{said} (call {last.n})" if said_by.count(said) > 1 else said, last)
            for signature, (outcome, said, last) in rows.items()}


def sentence(wording: Wording, outcome: str, what: str) -> str:
    return getattr(wording, outcome).format(what=what)


def effect_lines(done: Mapping, named: frozenset, unfinished: tuple, wording: Wording, plain: bool = False) -> list:
    """What `enforce` says itself: every write that `named` does not hold, whatever became of it, and every plan step that did
    not finish. `plain` names each call by its tool, for when the described phrases can not be sent."""
    if plain:
        done = _apart({signature: (outcome, last.tool, last) for signature, (outcome, _said, last) in done.items()})
    lines = [sentence(wording, outcome, said) for wanted in _ORDER for signature, (outcome, said, _r) in done.items()
             if outcome == wanted and signature not in named]
    lines += [wording.step.format(n=n, why=status.replace("_", " ")) for n, status in unfinished]
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES] + [wording.more.format(n=len(lines) - MAX_LINES)]
    return lines


# ------------------------------------------------------------------------------------------------ what a review found
def part_state(codes) -> str:
    """The PartState of one part, from all of its codes."""
    found = set(codes)
    if found & set(_CONTRADICTING):
        return PartState.CONTRADICTED
    if "stale" in found:
        return PartState.STALE
    if "incomplete_evidence" in found:
        return PartState.INCOMPLETE
    for state, passing in ((PartState.REPORTED, {"backed", "reported"}), (PartState.DECLARED, {"derived", "unverified"}),
                           (PartState.VERIFIED, {"confirmed", "not_done", "not_known"})):
        if found and found <= passing:
            return state
    return PartState.UNSUPPORTED


def failures(checks: tuple) -> tuple:
    """(part number, code, PartState) of each check that did not pass."""
    bad = [(number, code) for number, verdict, code in checks if verdict == Verdict.FAILED or code == "check_error"]
    return tuple((number, code, part_state(c for n, c in bad if n == number)) for number, code in bad)


def violation(review: "Review") -> bool:
    """Is this a reply that `enforce` may not deliver? A check that broke has shown nothing, so it is one."""
    return (review.state in (ClaimsState.CONTRADICTED, ClaimsState.UNSUPPORTED)
            or any(code == "check_error" for _n, _v, code in review.checks))


# ------------------------------------------------------------------------------------------------ the checks
def _usable(record, note, effectful: Callable[[str], bool]) -> bool:
    if record.state != CallState.DONE or record.withheld or note.valid in (Verdict.FAILED, Verdict.INCONCLUSIVE):
        return False
    return not (effectful(record.tool) and _doubt(record, note)[0])


def _hidden(text: str) -> bool:
    """A word mixing two alphabets: what it says can not be read by a word list."""
    return _mixed_word(unicodedata.normalize("NFKC", clean_text(text)[0]))


def _left_out(done: Mapping, named: set, unfinished: tuple, wording: Wording) -> list:
    """What is said in place of a sentence that was held back: the open writes and steps, in the server's words."""
    lines = [sentence(wording, outcome, said) for signature, (outcome, said, _r) in done.items()
             if signature not in named and outcome in (WriteOutcome.NOT_DONE, WriteOutcome.NOT_KNOWN)]
    lines += [wording.step.format(n=n, why=status.replace("_", " ")) for n, status in unfinished]
    return lines + [wording.held]


def review(reply: str, *, records: tuple, signatures: tuple, notes: tuple, given: frozenset, stale: Callable[[int], str],
           effectful: Callable[[str], bool], what: Callable[[str, str], str], task: str, wording: Wording, max_chars: int,
           max_parts: int, unfinished: tuple = (), enforce: bool = False) -> Review:
    """Check one final reply. `records`, `signatures` and `notes` are the run's, in one order; `given` the numbers of the calls
    this reply was told about; `stale(n)` why a result is no longer current, or ""; `unfinished` (number, status) of each plan
    step that did not finish.

    One thing is not only reported: while a write is not done or not known, or a step did not finish, a sentence of the model's
    that announces an action or a check is not delivered. Only an `observed` sentence that passed may still say that it looked.

    With `enforce` the answer also labels what the model says it has not checked, says every write no part spoke of, and a reply
    with no parts fails."""
    done = writes(records, signatures, notes, effectful, what)
    pending = bool(unfinished) or any(o in (WriteOutcome.NOT_DONE, WriteOutcome.NOT_KNOWN) for o, _w, _r in done.values())
    parts = parse_reply(reply, max_chars, max_parts)
    if parts is None:                                       # not the shape: none of it is backed by anything
        checks = [(0, Verdict.FAILED, "bad_reply")]
        action, check, server = _announced(reply, wording)
        if action or check or server:
            checks.append((0, Verdict.FAILED, "completion_claimed"))
        if pending and (action or check or server or _hidden(reply)):
            return Review(" ".join(_left_out(done, set(), unfinished, wording)), ClaimsState.UNSUPPORTED, tuple(checks),
                          writes=done)
        return Review(reply, ClaimsState.UNSUPPORTED, tuple(checks), writes=done)

    if enforce and not parts:                               # an answer that says nothing has not been checked
        return Review("", ClaimsState.UNSUPPORTED, ((0, Verdict.FAILED, "no_parts"),), writes=done)

    by_id = {f"call_{r.n}": (r, s, n) for r, s, n in zip(records, signatures, notes) if r.n in given}
    task_text = _norm(task, "NFKC")
    checks: list = []
    sentences: list = []
    named: set = set()
    held = False
    verdicts: set = set()                                   # supported | backed | unconfirmed | unsupported | contradicted

    for number, part in enumerate(parts, 1):
        codes: list = []
        outcome = ""
        if part.kind == "action":
            call = by_id.get(part.evidence[0]) if len(part.evidence) == 1 else None
            if part.has_text or part.values or len(part.evidence) != 1:
                codes.append("wrong_call")
            elif call is None:
                codes.append("unknown_evidence")
            elif call[1] not in done:
                codes.append("wrong_call")                  # a read, or a call of no tool
            else:
                outcome, said, _record = done[call[1]]
                named.add(call[1])
                sentences.append(sentence(wording, outcome, said))
        else:
            results: list = []
            if part.kind != "unverified" and not part.evidence:
                codes.append("no_evidence")
            for evidence in part.evidence:
                call = by_id.get(evidence)
                if call is None:
                    codes.append("unknown_evidence")
                    continue
                record, _signature, note = call
                if not _usable(record, note, effectful):
                    codes.append("evidence_unusable")
                    continue
                results.append(note.text)
                if stale(record.n):
                    codes.append("stale")
                if note.cut or note.valid == Verdict.PARTIAL:
                    codes.append("incomplete_evidence")
            if part.kind == "observed":
                said = _norm(part.text)
                if not part.values:
                    codes.append("no_value")
                for value in part.values:
                    wanted = _norm(value)
                    if results and not any(holds(_norm(text), wanted) for text in results):
                        codes.append("value_not_found")
                    if not holds(said, wanted):
                        codes.append("number_not_backed")
                backed = [_norm(v, "NFKC") for v in part.values]
                for found in _NUMBER.findall(_norm(part.text, "NFKC")):
                    if not any(holds(value, found) for value in backed) and not holds(task_text, found):
                        codes.append("number_not_backed")
            mixed = _hidden(part.text)
            if mixed:
                codes.append("ambiguous_text")              # letters of two alphabets in one word hide what it says
            action, check, server = _announced(part.text, wording)
            passing = part.kind == "observed" and not codes
            # a passing observed part may use a word its own result holds: that is reporting data, not announcing
            reported = passing and all(any(_has_word(_plain(t), word) for t in results) for word in action)
            hold = pending and bool(action or server or mixed or (check and not passing))
            if server or (check and not passing) or (action and not reported) or (hold and action):
                codes.append("completion_claimed")
            if hold:
                held = True
            else:
                label = f"{wording.label} " if enforce and part.kind != "observed" else ""
                sentences.append(label + part.text.strip())

        codes = list(dict.fromkeys(codes))
        if codes:
            verdicts.add("contradicted" if any(c in _CONTRADICTING for c in codes) else "unsupported")
            checks.extend((number, Verdict.FAILED, code) for code in codes)
        elif part.kind == "action" and outcome != WriteOutcome.REPORTED:
            verdicts.add("supported")
            checks.append((number, Verdict.PASSED, outcome))
        else:
            # strict (D11): the model's own sentence is never `supported`, even when every value was found
            word = {"observed": "backed", "action": "reported"}.get(part.kind, part.kind)
            verdicts.add("backed" if part.kind == "observed" else "unconfirmed")
            checks.append((number, Verdict.INCONCLUSIVE, word))

    unsaid = any(outcome == WriteOutcome.REPORTED and signature not in named for signature, (outcome, _w, _r) in done.items())
    if "contradicted" in verdicts:
        state = ClaimsState.CONTRADICTED
    elif "unsupported" in verdicts:
        state = ClaimsState.UNSUPPORTED
    elif verdicts == {"supported"} and not unsaid:
        state = ClaimsState.SUPPORTED
    else:
        state = ClaimsState.UNCHECKED
    if enforce:
        sentences += effect_lines(done, frozenset(named), unfinished, wording)
    elif held:
        sentences += _left_out(done, named, unfinished, wording)
    return Review(" ".join(sentences) or wording.nothing, state, tuple(checks), frozenset(named), done)


def notices(*, done: Mapping, named: frozenset, read_failures: tuple, steps: tuple, outcomes: tuple, wording: Wording) -> tuple:
    """What has to be told whatever the answer says: a write not done or not known that no action part spoke of, a read that was
    not made good, and a plan step that did not finish. Fixed sentences, step numbers and tool names: no model text."""
    out = [Notice("call", record.n, record.tool, outcome, sentence(wording, outcome, said))
           for signature, (outcome, said, record) in done.items()
           if signature not in named and outcome in (WriteOutcome.NOT_DONE, WriteOutcome.NOT_KNOWN)]
    out += [Notice("call", n, tool, WriteOutcome.NOT_DONE, sentence(wording, WriteOutcome.NOT_DONE, tool))
            for n, tool in read_failures]
    status_of = dict(outcomes)
    for step in steps:
        status = status_of.get(step.id, "stopped")
        if status != "ok":
            out.append(Notice("step", step.number, "", status,
                              wording.step.format(n=step.number, why=status.replace("_", " "))))
    return tuple(out)


__all__ = ["Notice", "Part", "Review", "WriteOutcome", "parse_reply", "review", "notices", "writes", "phrase", "holds", "unchecked",
           "effect_lines", "part_state", "failures", "violation", "MAX_LINES",
           "ACTION_WORDS", "CHECK_WORDS", "SERVER_WORDS"]
