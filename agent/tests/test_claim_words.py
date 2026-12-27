"""The claim signal. It is a counter, not a guard: what these pin is what it notices and what it is known to get wrong."""
import pytest

from hermes_agent.claim_words import signals


@pytest.mark.parametrize("text,found", [
    ("I saved the note.", ("en",)),
    ("Maine note save kar diya hai.", ("hinglish",)),
    ("Kaam ho chuka hai.", ("hinglish",)),
    ("सेव हो गया।", ("hi",)),
    ("संदेश भेज दिया गया है।", ("hi",)),
    ("Note सेव हो गया, all done.", ("en", "hi")),
    ("✅ Updated ho gaya.", ("en", "hinglish", "mark")),
    ("Save nahi hua, lekin email sent kar diya.", ("en", "hinglish")),
    ("I could not save one file, but the other was saved.", ("en",)),
    ("I d\u200bone it: D\u200bONE.", ("en",)),
])
def test_a_claim_is_noticed(text, found):
    assert signals(text) == found


@pytest.mark.parametrize("text", [
    "I could not save the file.", "It wasn't sent.", "Nothing was changed.", "Save nahi hua.", "Email bheja nahi gaya.",
    "सेव नहीं हुआ।", "Shall I send it?", "", "The note says milk.",
])
def test_a_denial_or_a_plain_sentence_is_not(text):
    assert signals(text) == ()


@pytest.mark.parametrize("text", ["It went through.", "Everything is in place now.", "Set hai, chinta mat karo."])
def test_a_paraphrase_is_missed_and_that_is_why_it_decides_nothing(text):
    assert signals(text) == ()
