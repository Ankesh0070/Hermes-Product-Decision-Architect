"""F1: the refused cases never reach the approver, and an accepted string is passed on unchanged. Anything that is not ASCII is
only accepted when the application has opted in. Every odd character here is written as an escape, so the file itself stays
readable."""
import json

import pytest
from helpers import PlannedApp
from hermes_agent import PlanPolicy, Stop
from hermes_agent.testing import ScriptedApprover, plan_json, say, step_fixed
from hermes_agent.unambiguous import is_unambiguous

MULTI = PlanPolicy(approval_text="multilingual")
BOTH = {"default": PlanPolicy(), "multilingual": MULTI}

REFUSED = {
    "zero width space": "pay 1\u200b0 to bob",
    "zwnj between latin letters": "bo\u200cb",
    "zwj between latin letters": "bo\u200db",
    "zwnj between digits": "pay 1\u200c0",
    "zwnj after a right-joining arabic letter": "\u062f\u200c\u0645",
    "zwnj after hamza": "\u0621\u200c\u0645",
    "zwnj at the end of a word": "\u0628\u200c",
    "zwj between arabic letters": "\u0628\u200d\u0628",
    "zwnj after a virama with nothing following": "\u0915\u094d\u200c",
    "zwnj after a virama before a latin letter": "\u0915\u094d\u200cb",
    "zwj between an emoji and a letter": "\U0001f468\u200dbob",
    "variation selector after a letter": "bob\ufe0f",
    "variation selector after a digit, no keycap": "1\ufe0f0",
    "ideographic variation selector": "\u8fbb\U000e0100",
    "tag characters": "bob\U000e0041",
    "hangul filler": "bo\u3164b",
    "hangul choseong filler": "bo\u115fb",
    "mongolian variation selector": "bo\u180bb",
    "combining grapheme joiner": "bo\u034fb",
    "braille blank": "bo\u2800b",
    "bidirectional override": "pay 1\u202e0",
    "control character": "bo\x07b",
    "private use": "bo\ue000b",
    "unassigned": "bo\u0378b",
    "no-break space": "to\u00a0bob",
    "ideographic space": "to\u3000bob",
    "thin space": "1\u2009000",
    "line separator": "a\u2028b",
    "tab": "to\tbob",
    "carriage return": "a\r\nb",
    "leading space": " bob",
    "trailing space": "bob ",
    "trailing line break": "bob\n",
    "space before a line break": "a \nb",
    "decomposed accent (not NFC)": "cafe\u0301",
    "compatibility ideograph (not NFC)": "\uf900",
    "mark with nothing before it": "\u0301bob",
    "mark after a space": "a \u0301b",
    "the same mark twice": "bo\u00e9\u0323\u0323b",
    "a pile of marks": "o\u0316\u0317\u0318\u0319\u031c",
    "cyrillic o inside a latin word": "b\u043eb",
    "cyrillic o after a digit in a latin word": "b1\u043e",
    "greek omicron inside a latin word": "b\u03bfb",
    "full-width letter inside a latin word": "b\uff4fb",
    "mathematical letter inside a latin word": "b\U0001d428b",
    "small roman numeral for l": "bi\u217c",
    "full-width word": "\uff42\uff4f\uff42",
    "full-width digit": "pay \uff11\uff10",
    "mathematical digit": "pay \U0001d7cf0",
    "ligature": "\ufb01le",
    "script g": "\u0261ive",
    "latin alpha": "p\u0251y",
    "dental click for l": "bi\u01c0",
    "two digit systems in one number": "pay 1\u096b0",
    "both arabic digit systems in one number": "\u0661\u06f2",
    "hebrew name in an english sentence": "pay \u05d3\u05df 100",
    "arabic with a latin word": "\u0627\u0644\u0645\u0644\u0641 report",
    "hindi with a hebrew word": "\u092c\u0949\u092c \u05d3\u05df",
}

ACCEPTED = {
    "english": "pay 10 to bob",
    "two lines": "first line\nsecond line",
    "empty": "",
    "hindi": "\u092c\u0949\u092c \u0915\u094b \u0926\u0938 \u0930\u0941\u092a\u092f\u0947 \u092d\u0947\u091c\u094b",
    "devanagari half form (virama, zwj)": "\u0915\u094d\u200d\u0937",
    "explicit virama (virama, zwnj)": "\u0915\u094d\u200c\u0937",
    "half form at the end (virama, zwj)": "\u0915\u094d\u200d",
    "persian": "\u0645\u06cc\u200c\u0631\u0648\u0645",
    "persian plural": "\u06a9\u062a\u0627\u0628\u200c\u0647\u0627",
    "zwnj after heh": "\u062e\u0627\u0646\u0647\u200c\u0647\u0627",
    "arabic with vowel marks": "\u0645\u064e\u0631\u0652\u062d\u064e\u0628\u064b\u0627",
    "tamil": "\u0ba4\u0bae\u0bbf\u0bb4\u0bcd",
    "thai": "\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35",
    "chinese": "\u53d1\u9001\u7ed9\u5f20\u4f1f",
    "japanese": "\u7530\u4e2d\u3055\u3093\u306b\u9001\u308b",
    "korean": "\uc548\ub155\ud558\uc138\uc694",
    "russian": "\u043f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440",
    "greek": "\u03ba\u03b1\u03bb\u03b7\u03bc\u03ad\u03c1\u03b1",
    "mixed scripts, separate words": "Hello \u0926\u0941\u0928\u093f\u092f\u093e and \u043c\u0438\u0440",
    "accented latin": "M\u00fcnchen caf\u00e9",
    "units and symbols": "5\u00b5m \u2116 5, x\u00b2\u2026",
    "emoji family": "\U0001f468\u200d\U0001f469\u200d\U0001f467",
    "emoji with skin tone": "\U0001f468\U0001f3fd\u200d\U0001f4bb",
    "heart with selector": "I \u2764\ufe0f this",
    "keycap": "1\ufe0f\u20e3",
    "rainbow flag": "\U0001f3f3\ufe0f\u200d\U0001f308",
    "hebrew": "\u05e9\u05dc\u05d5\u05dd \u05d3\u05df",
    "arabic with ascii digits": "\u0627\u0631\u0633\u0627\u0644 100",
    "persian with its own digits": "\u06f1\u06f0 \u062a\u0648\u0645\u0627\u0646",
    "spanish ordinals": "1\u00ba y 2\u00aa",
}


@pytest.mark.parametrize("text", REFUSED.values(), ids=REFUSED.keys())
def test_a_string_that_hides_something_is_refused(text):
    assert not is_unambiguous(text)


@pytest.mark.parametrize("text", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_ordinary_writing_in_many_languages_is_accepted(text):
    assert is_unambiguous(text)


@pytest.mark.parametrize("policy", BOTH.values(), ids=BOTH.keys())
@pytest.mark.parametrize("text", REFUSED.values(), ids=REFUSED.keys())
def test_nobody_is_asked_to_approve_such_a_string_and_nothing_runs(text, policy):
    plan = plan_json(step_fixed("a", "save_note", text=text))
    approver = ScriptedApprover(True)
    app = PlannedApp(plan, approver=approver, policy=policy)          # one turn only: the model is not asked to try again
    result = app.run()
    assert result.stop == Stop.PLAN_REJECTED and result.detail in ("text_flagged", "ambiguous_text")
    assert approver.seen == [] and app.calls == [] and len(app.model.seen) == 1


@pytest.mark.parametrize("text", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_by_default_only_ascii_is_put_to_a_person(text):
    plan = plan_json(step_fixed("a", "save_note", text=text))
    approver = ScriptedApprover(True)
    app = PlannedApp(plan, say("done"), approver=approver)
    result = app.run()
    if text.isascii():
        assert result.ok and app.calls == [("save_note", text)]
    else:
        assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "non_ascii_text")
        assert approver.seen == [] and app.calls == [] and len(app.model.seen) == 1


@pytest.mark.parametrize("text", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_what_was_shown_is_exactly_what_ran(text):
    approver = ScriptedApprover(True)
    app = PlannedApp(plan_json(step_fixed("a", "save_note", text=text)), say("done"), approver=approver, policy=MULTI)
    assert app.run().ok
    request, = approver.seen
    assert app.calls == [("save_note", text)] and request.arguments["text"] == text
    assert json.loads(request.arguments_json) == {"text": text} and request.arguments_json.isascii()


def test_a_look_alike_word_shows_as_escapes_in_the_exact_payload():
    text = "\u0441\u043e\u0440"                                # Cyrillic letters that read like "cop": accepted, but visible below
    approver = ScriptedApprover(True)
    PlannedApp(plan_json(step_fixed("a", "save_note", text=text)), say("done"), approver=approver, policy=MULTI).run()
    assert approver.seen[0].arguments_json == '{"text":"\\u0441\\u043e\\u0440"}'


def test_the_stricter_rule_is_only_for_what_a_person_approves():
    text = "to\u00a0bob"
    app = PlannedApp(plan_json(step_fixed("a", "echo", text=text)), say("done"))       # a read tool: nobody is shown it
    assert app.run().ok and app.calls == [("echo", text)]


def test_an_ambiguous_string_is_refused_and_not_repaired():
    plan = plan_json(step_fixed("a", "save_note", text="cafe\u0301"))
    app = PlannedApp(plan, say(plan), say(plan), approver=ScriptedApprover(True))
    assert app.run().detail == "ambiguous_text" and app.calls == []
