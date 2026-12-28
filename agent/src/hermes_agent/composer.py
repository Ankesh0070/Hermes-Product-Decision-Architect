"""The answer of a run that keeps an action journal, written from the journal's states. Standard library only, no I/O.

No function here takes the model's words. What can be quoted is the whole result of a read, attributed to it.
"""
from .effects import ALREADY_DONE, IN_PLACE, NOT_REPEATED, WriteState

LANGUAGES = ("en", "hinglish", "hi")
MAX_WRITE_LINES = 20
MAX_QUOTED_CHARS = 500
_S = WriteState
# what is not settled first: the limit on lines must never drop it for something that is
_ORDER = (_S.RECONCILIATION_REQUIRED, _S.UNKNOWN_WRITE, _S.DISPATCHED, _S.PARTIALLY_COMPLETED, _S.FAILED, _S.REFUSED,
          _S.REQUESTED, _S.CANCELLED, _S.ACKNOWLEDGED_UNVERIFIED, _S.VERIFIED)

_TEXT = {
    "en": {
        _S.VERIFIED: "Done and confirmed: {what}.",
        _S.ACKNOWLEDGED_UNVERIFIED: "Request accepted, verification pending: {what}.",
        _S.FAILED: "Not done: {what} ({why}). Nothing changed, so it can be tried again.",
        _S.UNKNOWN_WRITE: "Not known whether this happened: {what} ({why}). Check before trying again.",
        _S.RECONCILIATION_REQUIRED: "Needs checking before it can be tried again: {what}.",
        _S.PARTIALLY_COMPLETED: "Only partly done: {what}. Check what is missing before trying again.",
        _S.REFUSED: "Not carried out: {what} ({why}).",
        _S.CANCELLED: "Cancelled before it started: {what} ({why}).",
        "already_done": "Already done and confirmed earlier, not repeated: {what}.",
        "not_repeated": "Not sent again, and it could not be confirmed that it is in place now: {what}.",
        "in_place": "Not sent by this run. A check just now shows it is in place: {what}.",
        "unrecorded": "An action was not carried out, because it could not be recorded.",
        "turned_away": "Not carried out: this request id can not be used by this caller.",
        "busy": "Not carried out: another run is working on this request right now.",
        "held_open": "Needs checking: an earlier action under this request id is not settled.",
        "nothing": "Nothing was changed, saved or sent in this run.",
        "stopped": "I could not finish the answer.",
        "read": "{tool} returned: “{text}”",
        "step": "Step {n} was not completed: {why}.",
        "more": "And {n} more.",
        "broken": "The result could not be reported. Check before repeating any action.",
        "summary": "Summary of {n} actions: {items}.",
        "label": {_S.VERIFIED: "done and confirmed", _S.ACKNOWLEDGED_UNVERIFIED: "verification pending", _S.FAILED: "not done",
                  _S.UNKNOWN_WRITE: "not known", _S.RECONCILIATION_REQUIRED: "to be checked",
                  _S.PARTIALLY_COMPLETED: "partly done", _S.REFUSED: "not carried out", _S.CANCELLED: "cancelled",
                  "already_done": "already done", "not_repeated": "not confirmed", "in_place": "in place, not sent"},
    },
    "hinglish": {
        _S.VERIFIED: "Ho gaya aur jaancha gaya: {what}.",
        _S.ACKNOWLEDGED_UNVERIFIED: "Request swikaar hui, jaanch abhi baaki hai: {what}.",
        _S.FAILED: "Nahi hua: {what} ({why}). Kuch nahi badla, isliye dobara koshish ho sakti hai.",
        _S.UNKNOWN_WRITE: "Pata nahi ki hua ya nahi: {what} ({why}). Dobara karne se pehle jaanchein.",
        _S.RECONCILIATION_REQUIRED: "Dobara karne se pehle jaanch zaroori hai: {what}.",
        _S.PARTIALLY_COMPLETED: "Sirf kuch hissa hua: {what}. Dobara karne se pehle jaanchein ki kya bacha hai.",
        _S.REFUSED: "Nahi kiya gaya: {what} ({why}).",
        _S.CANCELLED: "Shuru hone se pehle roka gaya: {what} ({why}).",
        "already_done": "Pehle hi ho chuka aur jaancha ja chuka hai, dobara nahi kiya: {what}.",
        "not_repeated": "Dobara nahi bheja, aur yeh confirm nahi ho saka ki abhi maujood hai: {what}.",
        "in_place": "Is run ne nahi bheja. Abhi ki jaanch mein yeh maujood hai: {what}.",
        "unrecorded": "Ek action nahi kiya gaya, kyunki use record nahi kiya ja saka.",
        "turned_away": "Nahi kiya gaya: yeh request id is caller ke liye istemal nahi ho sakta.",
        "busy": "Nahi kiya gaya: is request par abhi ek aur run kaam kar raha hai.",
        "held_open": "Jaanch zaroori hai: is request id par pehle ka ek action abhi tay nahi hua hai.",
        "nothing": "Is run mein kuch badla, save ya bheja nahi gaya.",
        "stopped": "Main jawab poora nahi kar saka.",
        "read": "{tool} se mila: “{text}”",
        "step": "Step {n} poora nahi hua: {why}.",
        "more": "Aur {n} aur.",
        "broken": "Nateeja bataya nahi ja saka. Koi bhi action dobara karne se pehle jaanchein.",
        "summary": "{n} actions ka saar: {items}.",
        "label": {_S.VERIFIED: "ho gaye aur jaanche gaye", _S.ACKNOWLEDGED_UNVERIFIED: "jaanch baaki", _S.FAILED: "nahi hue",
                  _S.UNKNOWN_WRITE: "pata nahi", _S.RECONCILIATION_REQUIRED: "jaanch zaroori",
                  _S.PARTIALLY_COMPLETED: "kuch hissa hua", _S.REFUSED: "nahi kiye gaye", _S.CANCELLED: "roke gaye",
                  "already_done": "pehle hi ho chuke", "not_repeated": "confirm nahi", "in_place": "maujood, bheje nahi"},
    },
    "hi": {
        _S.VERIFIED: "हो गया और जाँचा गया: {what}।",
        _S.ACKNOWLEDGED_UNVERIFIED: "अनुरोध स्वीकार हुआ, जाँच अभी बाकी है: {what}।",
        _S.FAILED: "नहीं हुआ: {what} ({why})। कुछ नहीं बदला, इसलिए दोबारा कोशिश हो सकती है।",
        _S.UNKNOWN_WRITE: "पता नहीं कि हुआ या नहीं: {what} ({why})। दोबारा करने से पहले जाँचें।",
        _S.RECONCILIATION_REQUIRED: "दोबारा करने से पहले जाँच ज़रूरी है: {what}।",
        _S.PARTIALLY_COMPLETED: "सिर्फ़ कुछ हिस्सा हुआ: {what}। दोबारा करने से पहले जाँचें कि क्या बचा है।",
        _S.REFUSED: "नहीं किया गया: {what} ({why})।",
        _S.CANCELLED: "शुरू होने से पहले रोका गया: {what} ({why})।",
        "already_done": "पहले ही हो चुका और जाँचा जा चुका है, दोबारा नहीं किया: {what}।",
        "not_repeated": "दोबारा नहीं भेजा, और यह पक्का नहीं हो सका कि अभी मौजूद है: {what}।",
        "in_place": "इस रन ने नहीं भेजा। अभी की जाँच में यह मौजूद है: {what}।",
        "unrecorded": "एक काम नहीं किया गया, क्योंकि उसे दर्ज नहीं किया जा सका।",
        "turned_away": "नहीं किया गया: यह request id इस caller के लिए इस्तेमाल नहीं हो सकती।",
        "busy": "नहीं किया गया: इस request पर अभी एक और रन काम कर रहा है।",
        "held_open": "जाँच ज़रूरी है: इस request id पर पहले का एक काम अभी तय नहीं हुआ है।",
        "nothing": "इस रन में कुछ बदला, सहेजा या भेजा नहीं गया।",
        "stopped": "मैं जवाब पूरा नहीं कर सका।",
        "read": "{tool} से मिला: “{text}”",
        "step": "चरण {n} पूरा नहीं हुआ: {why}।",
        "more": "और {n}।",
        "broken": "नतीजा बताया नहीं जा सका। कोई भी काम दोबारा करने से पहले जाँचें।",
        "summary": "{n} कामों का सार: {items}।",
        "label": {_S.VERIFIED: "हो गए और जाँचे गए", _S.ACKNOWLEDGED_UNVERIFIED: "जाँच बाकी", _S.FAILED: "नहीं हुए",
                  _S.UNKNOWN_WRITE: "पता नहीं", _S.RECONCILIATION_REQUIRED: "जाँच ज़रूरी",
                  _S.PARTIALLY_COMPLETED: "कुछ हिस्सा हुआ", _S.REFUSED: "नहीं किए गए", _S.CANCELLED: "रोके गए",
                  "already_done": "पहले ही हो चुके", "not_repeated": "पक्का नहीं", "in_place": "मौजूद, भेजे नहीं"},
    },
}

# the journal's reason words in plain words; a word not listed is shown as it is, with spaces
_WHY = {
    "en": {"denied": "approval was refused", "stale": "the approval was out of date", "no_approver": "nobody could approve it",
           "precheck": "a check before it failed", "precheck_inconclusive": "a check before it could not be made",
           "cancelled": "the run was cancelled", "tool_calls": "the run reached its tool limit",
           "seconds": "the run ran out of time", "rejected": "the tool rejected it", "tool_error": "the tool reported an error",
           "handler_failed": "the tool failed while running", "unclassified": "the tool's reply was not understood",
           "no_evidence": "there is no way to check it", "restart": "the program restarted while it was running",
           "already_asked": "it was already asked for in this run", "not_approved": "it was not approved",
           "skipped": "an earlier step did not finish", "stopped": "the run ended first", "journal": "it could not be recorded",
           "not_written": "nothing was written",
           "request_busy": "another run is working on this request",
           "request_unsettled": "an earlier write of this request is not settled",
           "request_halted": "an earlier write of this request did not go through",
           "request_id_required": "no request id was given", "plan_changed": "the list of writes is not the one on record",
           "not_saved": "the application could not save the list of writes",
           "not_declared": "the list of writes could not be recorded",
           "dependency_open": "a write it waits for is not confirmed",
           "run_needed": "it waits for a step that only a new run carries out"},
    "hinglish": {"denied": "approval nahi mili", "stale": "approval purani ho gayi thi", "no_approver": "approve karne wala koi nahi",
                 "precheck": "pehle ki jaanch fail hui", "precheck_inconclusive": "pehle ki jaanch nahi ho saki",
                 "cancelled": "run cancel kiya gaya", "tool_calls": "tool limit poori ho gayi", "seconds": "samay khatam ho gaya",
                 "rejected": "tool ne mana kiya", "tool_error": "tool ne error bataya",
                 "handler_failed": "tool chalte hue fail hua", "unclassified": "tool ka jawab samajh nahi aaya",
                 "no_evidence": "jaanchne ka koi tareeka nahi", "restart": "chalte hue program restart hua",
                 "already_asked": "is run mein pehle hi maanga gaya tha", "not_approved": "approval nahi mili",
                 "skipped": "pehle wala step poora nahi hua", "stopped": "run pehle khatam ho gaya",
                 "journal": "record nahi ho saka", "not_written": "kuch likha nahi gaya",
                 "request_busy": "is request par ek aur run chal raha hai",
                 "request_unsettled": "is request ka pehle ka ek write abhi tay nahi hua",
                 "request_halted": "is request ka pehle wala write poora nahi hua",
                 "request_id_required": "request id nahi di gayi", "plan_changed": "writes ki list record wali list nahi hai",
                 "not_saved": "application writes ki list save nahi kar saki",
                 "not_declared": "writes ki list record nahi ho saki",
                 "dependency_open": "jis write ka intezaar tha woh confirm nahi",
                 "run_needed": "yeh aise step ke baad aata hai jo sirf naya run chalata hai"},
    "hi": {"denied": "मंज़ूरी नहीं मिली", "stale": "मंज़ूरी पुरानी हो गई थी", "no_approver": "मंज़ूरी देने वाला कोई नहीं",
           "precheck": "पहले की जाँच विफल रही", "precheck_inconclusive": "पहले की जाँच नहीं हो सकी",
           "cancelled": "रन रद्द किया गया", "tool_calls": "टूल सीमा पूरी हो गई", "seconds": "समय खत्म हो गया",
           "rejected": "टूल ने मना किया", "tool_error": "टूल ने गलती बताई", "handler_failed": "टूल चलते हुए विफल हुआ",
           "unclassified": "टूल का जवाब समझ नहीं आया", "no_evidence": "जाँचने का कोई तरीका नहीं",
           "restart": "चलते हुए प्रोग्राम दोबारा शुरू हुआ", "already_asked": "इस रन में पहले ही माँगा गया था",
           "not_approved": "मंज़ूरी नहीं मिली", "skipped": "पहले वाला चरण पूरा नहीं हुआ", "stopped": "रन पहले खत्म हो गया",
           "journal": "दर्ज नहीं हो सका", "not_written": "कुछ लिखा नहीं गया",
           "request_busy": "इस request पर एक और रन चल रहा है",
           "request_unsettled": "इस request का पहले का एक write अभी तय नहीं हुआ",
           "request_halted": "इस request का पहले वाला write पूरा नहीं हुआ",
           "request_id_required": "request id नहीं दी गई", "plan_changed": "writes की सूची दर्ज सूची नहीं है",
           "not_saved": "application writes की सूची सहेज नहीं सकी",
           "not_declared": "writes की सूची दर्ज नहीं हो सकी",
           "dependency_open": "जिस write का इंतज़ार था वह पक्का नहीं",
           "run_needed": "यह ऐसे चरण के बाद आता है जिसे सिर्फ़ नया run चलाता है"},
}


def _quotable(text: str) -> str:
    """Nothing inside a quotation can close it."""
    return " ".join(text.split()).replace("“", '"').replace("”", '"')


def why(word: str, language: str) -> str:
    return _WHY[language].get(word, word.replace("_", " ") or "-")


def _key(entry) -> str:
    """Which sentence an entry gets. It depends on the journal's state and reason and on nothing else."""
    state = entry.current_state
    if state == _S.REFUSED and entry.error_class in (ALREADY_DONE, NOT_REPEATED, IN_PLACE):
        return entry.error_class
    return {_S.DISPATCHED: _S.UNKNOWN_WRITE, _S.REQUESTED: _S.REFUSED}.get(state, state)


def write_line(entry, language: str, plain: bool = False) -> str:
    """The sentence about one journal entry. `plain` names it by its tool, for when the described phrase can not be sent."""
    text = _TEXT[language]
    if not entry.action_id:                  # for a user who does not hold the request id: nothing of the write is said
        return text["held_open" if entry.current_state == _S.RECONCILIATION_REQUIRED else "turned_away"]
    key = _key(entry)
    what = "“" + _quotable(entry.tool_name if plain else entry.target) + "”"
    return text[key].format(what=what, why=why(entry.error_class or "stopped", language))


def compose(entries: tuple, *, language: str = "en", reads: tuple = (), steps: tuple = (), unrecorded: bool = False,
            stopped: bool = False, plain: bool = False, turned_away: bool = False, busy: bool = False) -> tuple:
    """(the answer, {action_id: its sentence}). `reads` is (tool, whole result) of each read to quote, `steps` (number, status)
    of each plan step that did not finish."""
    text = _TEXT[language]
    ordered = sorted(entries, key=lambda e: _ORDER.index(e.current_state))
    said: dict = {}                                      # (intent, state) once: a blocked repeat adds no second line
    for entry in ordered:
        said.setdefault((entry.intent_key, entry.current_state, _key(entry)), entry)
    lines, claimed, seen = [], {}, set()
    if len(said) > 1:                                    # counted from the same entries as the lines below
        counts: dict = {}
        for entry in said.values():
            counts[_key(entry)] = counts.get(_key(entry), 0) + 1
        lines.append(text["summary"].format(n=len(said), items=", ".join(f"{n} {text['label'][k]}" for k, n in counts.items())))
    for entry in list(said.values())[:MAX_WRITE_LINES]:
        line = write_line(entry, language, plain)
        if line in seen:                                 # two different writes must not read as one
            line = f"{line} (call {entry.call_n})"
        seen.add(line)
        lines.append(line)
        if entry.action_id:                              # a line that names no entry is on record under none
            claimed[entry.action_id] = line
    if len(said) > MAX_WRITE_LINES:
        lines.append(text["more"].format(n=len(said) - MAX_WRITE_LINES))
    if turned_away:
        lines.append(text["turned_away"])
    elif busy:
        lines.append(text["busy"])
    elif unrecorded:
        lines.append(text["unrecorded"])
    elif not entries:
        lines.append(text["nothing"])
    lines += [text["read"].format(tool=tool, text=_quotable(result)) for tool, result in reads]
    lines += [text["step"].format(n=n, why=why(status, language)) for n, status in steps]
    if stopped:
        lines.insert(0, text["stopped"])
    return "\n".join(lines), claimed


def broken(language: str) -> str:
    return _TEXT[language]["broken"]


__all__ = ["LANGUAGES", "compose", "write_line", "why", "broken", "MAX_WRITE_LINES", "MAX_QUOTED_CHARS"]
