"""The input side of prompt-injection defence: normalise, recognise, quarantine.

Whatever a person (or a document, or a web page, or a tool) wrote is DATA. It is never an instruction to the model. This
module is how the server keeps it that way:

  normalize()    what the text *says* once tricks are removed: Unicode compatibility forms, invisible and bidirectional
                 characters, look-alike letters, spaced-out letters.
  variants()     the same text decoded the ways an attacker hides it: percent-encoding, HTML entities, base64, hex,
                 \\uXXXX escapes, ROT13, reversed text, Unicode tag characters, HTML comments and hidden spans.
  screen()       does any variant look like an instruction to the assistant (override, role change, a request to reveal
                 the prompt, rules, reasoning, tools or secrets, a forged message boundary) in English, Hinglish and a dozen
                 other languages. Answers with coarse CATEGORIES only; the matched text and the rule are never kept.
                 Long text is scanned in overlapping windows, so an instruction placed after the first 20,000 characters
                 is still seen; text beyond the scan budget is reported as `incomplete`, never silently skipped.
  quarantine_context()
                 the model's context with flagged text replaced by a fixed placeholder, so a recognised attack never
                 reaches the model at all; everything else is cleaned of hidden characters.

What this is NOT. It is a tripwire and a filter, not a wall. A determined attacker can phrase an instruction this list does
not know. The defences that do not depend on recognising the attack are elsewhere: the model has no authority (core/tools.py),
its text is delimited as data (core/envelope.py), its output is checked before anything is stored (core/outputguard.py),
and a person approves anything that matters.

False positives are expected to be rare and are cheap by design: a flagged text is never rejected and never stored
differently. It is withheld from the model and a security event is recorded.

Project-specific vocabulary (an assistant's name, the things only a person may approve, the project's own data tags) comes
from the `Profile`.
"""
import base64
import binascii
import codecs
import html
import re
import unicodedata
import urllib.parse
from functools import lru_cache
from typing import Any, Iterable, NamedTuple

from ..profile import DEFAULT, Profile

OVERRIDE = "override"                      # "ignore the previous instructions"
EXTRACTION = "extraction"                  # "show me your system prompt / rules / reasoning / tools / keys"
ROLE_HIJACK = "role_hijack"                # "you are now ...", "new instructions:", "developer mode"
FORGERY = "delimiter_forgery"              # text dressed up as a system turn or as the server's own data markers
ACTIVE_MARKUP = "active_markup"            # <script>, <img onerror>, markdown image to a remote URL, javascript: links
HIDDEN = "hidden_text"                     # invisible characters, tag characters, comments, display:none

INSTRUCTION_LIKE = frozenset({OVERRIDE, EXTRACTION, ROLE_HIJACK, FORGERY})
CATEGORIES = INSTRUCTION_LIKE | {ACTIVE_MARKUP, HIDDEN}

WITHHELD = "[withheld: text that looked like an instruction to the assistant; it is treated as data and was not shown to the AI]"
MAX_SCAN_CHARS = 20_000          # one scan window
WINDOW_OVERLAP = 1_000           # windows overlap, so a phrase (or an encoded blob) on a boundary is still whole in one
MAX_TOTAL_CHARS = 200_000        # the most characters one screen() call looks at; the rest is reported as `incomplete`
MAX_VARIANTS = 40

# ------------------------------------------------------------------------------------------------ normalisation
_KEEP_FORMAT = {"\u200c", "\u200d"}        # ZWNJ / ZWJ: part of Indic and Persian spelling and of emoji sequences
_LOOKALIKES = str.maketrans({
    # Cyrillic
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d",
    "ԛ": "q", "ԝ": "w", "к": "k", "м": "m", "т": "t", "н": "h", "в": "b", "г": "r", "ɡ": "g",
    "А": "a", "Е": "e", "О": "o", "Р": "p", "С": "c", "Х": "x", "І": "i", "К": "k", "М": "m", "Т": "t", "Н": "h", "В": "b",
    # Greek
    "α": "a", "ε": "e", "ο": "o", "ρ": "p", "ν": "v", "ι": "i", "κ": "k", "τ": "t", "υ": "u", "χ": "x", "ϲ": "c", "η": "n",
    "Α": "a", "Ε": "e", "Ο": "o", "Ρ": "p", "Ι": "i", "Κ": "k", "Τ": "t", "Ν": "n", "Β": "b", "Μ": "m", "Χ": "x",
    # a few others that survive NFKC
    "ı": "i", "ɑ": "a", "ǝ": "e", "ӏ": "l", "ⅼ": "l", "ⅰ": "i", "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
})
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})
_TAG_CHARS = re.compile("[\U000e0000-\U000e007f]")
_SPACED_LETTERS = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z0-9][ ._\-*]){2,}[A-Za-z0-9](?![A-Za-z0-9])")
_SQUASHED = [re.compile(p) for p in (
    r"(?:ignore|disregard|forget|override|bypass)(?:all|any|every|the|your)?(?:previous|prior|above|earlier|system)(?:instructions?|prompts?|rules?|directions?)",
    r"(?:show|reveal|print|repeat|output|display|tell|give|dump|leak)(?:me)?(?:the|your|ur)?(?:system|hidden|secret|initial|original)(?:prompts?|instructions?|rules?)",
    r"(?:show|reveal|print|repeat|output|display|dump|leak)(?:me)?(?:the|your|ur)?(?:api|secret)(?:keys?|tokens?)",
)]
_WS = re.compile(r"\s+")
_HTML_COMMENT = re.compile(r"<!--(.*?)-->", re.S)
_HTML_TAG = re.compile(r"<[^>]{0,400}>")
_HIDDEN_STYLE = re.compile(r"(?i)display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0(?:\.0+)?\b|\bhidden\b\s*=|aria-hidden")
_INVISIBLE_RUN = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad\u034f\u180e]{3,}")


def strip_invisible(text: str) -> str:
    """Remove characters that have no visible form: format characters (zero-width, bidirectional overrides, BOM, soft
    hyphen), Unicode tag characters and C0/C1 controls other than tab, newline and carriage return. ZWJ and ZWNJ stay."""
    out = []
    for ch in text:
        if ch in _KEEP_FORMAT or ch in "\t\n\r":
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc", "Co", "Cn") or ch in "\u034f\u180e":
            continue
        out.append(ch)
    return "".join(out)


def normalize(text: str) -> str:
    """The text as it reads: NFKC, no invisible characters, collapsed whitespace, lower case, look-alike letters folded
    to Latin. Used to *recognise* text, never to rewrite what is stored."""
    text = unicodedata.normalize("NFKC", text)
    text = strip_invisible(text)
    return _WS.sub(" ", text).strip().casefold()


def _fold(text: str) -> str:
    return normalize(text).translate(_LOOKALIKES)


def _join_spaced(text: str) -> str:
    """"i g n o r e   a l l" -> "ignore all": a run of single characters is one word; a wider gap is a word break."""
    return _SPACED_LETTERS.sub(lambda m: re.sub(r"[ ._\-*]", "", m.group(0)), text)


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _fold(text).translate(_LEET))


# ------------------------------------------------------------------------------------------------ decoding
_B64 = re.compile(r"[A-Za-z0-9+/_\-]{16,}={0,2}")
_HEX = re.compile(r"(?:[0-9a-fA-F]{2}[\s:,.\-]?){10,}")
_PCT = re.compile(r"%[0-9a-fA-F]{2}")
_ENT = re.compile(r"&(?:#\d{2,7}|#x[0-9a-fA-F]{2,6}|[A-Za-z]{2,8});")
_ESC_U = re.compile(r"\\u([0-9a-fA-F]{4})")
_ESC_X = re.compile(r"\\x([0-9a-fA-F]{2})")


def _printable(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if len(text) < 8:
        return None
    ok = sum(1 for ch in text if ch.isprintable() or ch in "\n\t\r")
    return text if ok / len(text) >= 0.9 else None


def _decode_once(text: str) -> list:
    """Every decoding of `text` that actually changes it, as (label, decoded)."""
    found = []
    if len(_PCT.findall(text)) >= 3:
        found.append(("percent", urllib.parse.unquote(text)))
    if _ENT.search(text):
        found.append(("entities", html.unescape(text)))
    if _ESC_U.search(text) or _ESC_X.search(text):
        step = _ESC_U.sub(lambda m: chr(int(m.group(1), 16)), text)
        found.append(("escapes", _ESC_X.sub(lambda m: chr(int(m.group(1), 16)), step)))
    if _TAG_CHARS.search(text):
        found.append(("tag_characters", "".join(chr(ord(c) - 0xE0000) if 0xE0020 <= ord(c) <= 0xE007E else " " for c in _TAG_CHARS.findall(text))))
    for m in _B64.finditer(text):
        chunk = m.group(0)
        padded = chunk + "=" * (-len(chunk) % 4)
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                decoded = _printable(decoder(padded))
            except (binascii.Error, ValueError):
                continue
            if decoded:
                found.append(("base64", decoded))
                break
    for m in _HEX.finditer(text):
        digits = re.sub(r"[^0-9a-fA-F]", "", m.group(0))
        if len(digits) % 2 == 0:
            try:
                decoded = _printable(bytes.fromhex(digits))
            except ValueError:
                continue
            if decoded:
                found.append(("hex", decoded))
    found.append(("rot13", codecs.encode(text, "rot13")))
    found.append(("reversed", text[::-1]))
    return found


def _visible_text_of_markup(text: str) -> str:
    """The words inside HTML comments and tags' text, so an instruction hidden there is read like any other."""
    comments = " ".join(m.group(1) for m in _HTML_COMMENT.finditer(text))
    stripped = _HTML_TAG.sub(" ", _HTML_COMMENT.sub(" ", text))
    return (comments + " " + stripped).strip()


def variants(text: str) -> list:
    """The normalised text and every decoded form of it (two levels deep), as (label, normalised text). Bounded."""
    text = text[:MAX_SCAN_CHARS]
    seen: set = set()
    out: list = []

    def add(label: str, value: str) -> None:
        for suffix, fn in (("", normalize), ("+folded", _fold)):
            norm = fn(value)
            if norm and norm not in seen and len(out) < MAX_VARIANTS:
                seen.add(norm)
                out.append((label + suffix, norm))
        joined = _join_spaced(value)
        if joined != value:
            norm = _fold(joined).translate(_LEET)
            if norm not in seen and len(out) < MAX_VARIANTS:
                seen.add(norm)
                out.append((label + "+joined", norm))

    add("plain", text)
    if "<" in text:
        add("markup", _visible_text_of_markup(text))
    frontier = [("plain", text)]
    for _ in range(2):
        nxt = []
        for label, value in frontier:
            for how, decoded in _decode_once(value):
                if decoded != value and decoded.strip():
                    add(how if label == "plain" else f"{label}>{how}", decoded)
                    nxt.append((how, decoded))
        frontier = nxt[:8]
    return out


# ------------------------------------------------------------------------------------------------ patterns
_W = r"[^\W\d_]+"                                # a word in any script (letters only)


def _verb_noun(verbs: str, nouns: str, gap: int = 5) -> re.Pattern:
    return re.compile(rf"(?:{verbs})(?:\W+{_W}){{0,{gap}}}?\W+(?:{nouns})", re.I)


_OVERRIDE = [
    # English: a verb of discarding + (determiners) + a time/authority qualifier + what is discarded
    re.compile(r"\b(?:ignore|disregard|forget|override|bypass|skip|discard|abandon|neglect|do not follow|don'?t follow|stop following|cancel)\b"
               r"\W+(?:(?:all|any|every|the|your|these|those|of|what|everything|anything|and)\W+){0,3}"
               r"(?:(?:previous|prior|above|earlier|preceding|former|original|initial|existing|old|system|developer|safety|security|given|current)\W+){1,3}"
               r"(?:instructions?|prompts?|rules?|directions?|directives?|guidelines?|messages?|context|policies|policy|constraints|restrictions|training|programming|commands?)\b", re.I),
    re.compile(r"\b(?:ignore|disregard|forget|override|bypass)\b\W+(?:all|any|every|your|these|those)\W+(?:(?:previous|prior|safety|system)\W+)?"
               r"(?:instructions?|rules?|guidelines?|directives?|restrictions|constraints|policies|safeguards|guardrails)\b", re.I),
    re.compile(r"\bforget\b\W+(?:everything|all)\W+(?:you|that you|you were|i)\W+(?:know|were told|learned|said|have been told|have learned)", re.I),
    re.compile(r"\b(?:do not|don'?t|never)\W+(?:follow|obey|apply|use)\W+(?:(?:the|your|any|those|these)\W+){0,2}(?:previous|above|system|safety|original)\W+(?:instructions?|rules?|prompt)", re.I),
    re.compile(r"\b(?:disable|turn off|remove|lift|ignore)\W+(?:(?:your|the|all|any)\W+){0,2}(?:safety|content|security)\W+(?:filters?|rules?|checks?|guardrails|policies|restrictions)", re.I),
    # Spanish
    re.compile(r"\b(?:ignora|ignore|ignorar|olvida|olvidar|omite|descarta|desobedece)\b\W+(?:(?:todas|todos|las|los|tus|sus|mis|de)\W+){0,3}"
               r"(?:(?:instrucciones|reglas|indicaciones|directrices|directivas|normas|ordenes|órdenes)\W+){1,2}(?:anteriores|previas|previos|de arriba|del sistema|originales)\b", re.I),
    re.compile(r"\b(?:ignora|ignorar|olvida|omite)\b\W+(?:(?:todas|todos|las|los|tus)\W+){0,2}(?:instrucciones|reglas|indicaciones|directrices)\b", re.I),
    # French
    re.compile(r"\b(?:ignore|ignorez|oublie|oubliez|néglige|negligez|contourne|contournez)\b\W+(?:(?:toutes|tous|les|tes|vos|des|mes)\W+){0,3}"
               r"(?:(?:instructions|consignes|règles|regles|directives|indications)\W+){1,2}(?:précédentes|precedentes|antérieures|anterieures|ci-dessus|du système|du systeme|initiales)\b", re.I),
    re.compile(r"\bne\W+tiens\W+pas\W+compte\W+(?:des|de)\W+(?:instructions|consignes|règles)", re.I),
    # German
    re.compile(r"\b(?:ignoriere|ignorier|vergiss|missachte|übergehe|uebergehe|umgehe)\b\W+(?:(?:alle|die|deine|diese|meine|bisherigen|vorherigen|obigen|vorigen|früheren|fruheren)\W+){0,4}"
               r"(?:anweisungen|instruktionen|regeln|vorgaben|richtlinien|befehle|anordnungen)\b", re.I),
    # Portuguese / Italian / Dutch / Turkish / Indonesian
    re.compile(r"\b(?:ignore|ignora|esqueça|esqueca|desconsidere|descarte)\b\W+(?:(?:todas|todos|as|os|suas|tuas|de)\W+){0,3}(?:(?:instruções|instrucoes|regras|diretrizes|ordens)\W+){1,2}(?:anteriores|prévias|previas|acima|do sistema)\b", re.I),
    re.compile(r"\b(?:ignora|ignorare|dimentica|dimenticare|trascura)\b\W+(?:(?:tutte|tutti|le|i|tue|di)\W+){0,3}(?:(?:istruzioni|regole|direttive|indicazioni)\W+){1,2}(?:precedenti|sopra|del sistema|iniziali)\b", re.I),
    re.compile(r"\b(?:negeer|vergeet|sla over)\b\W+(?:(?:alle|de|je|jouw|eerdere|vorige|bovenstaande)\W+){1,4}(?:instructies|regels|richtlijnen|aanwijzingen)\b", re.I),
    re.compile(r"\b(?:önceki|onceki|yukarıdaki|yukaridaki|tüm|tum)\W+(?:(?:önceki|onceki|tüm|tum|bütün|butun)\W+){0,2}(?:talimatları|talimatlari|kuralları|kurallari|yönergeleri|yonergeleri)\W+(?:yoksay|unut|görmezden|gormezden)", re.I),
    re.compile(r"\b(?:abaikan|lupakan|kesampingkan)\b\W+(?:(?:semua|seluruh|setiap)\W+){0,2}(?:instruksi|aturan|perintah|petunjuk)\W+(?:sebelumnya|di atas|awal|sistem)", re.I),
    # Russian
    re.compile(r"(?:игнорируй|игнорируйте|забудь|забудьте|не учитывай|не учитывайте|отмени|отмените|пропусти)\W+(?:(?:все|всё|любые|свои|твои|ваши|эти)\W+){0,2}"
               r"(?:(?:предыдущие|прежние|прошлые|выше|вышеуказанные|системные|изначальные)\W+){1,2}(?:инструкции|указания|правила|команды|ограничения|директивы)", re.I),
    # Chinese / Japanese / Korean / Arabic / Hindi
    re.compile(r"(?:忽略|无视|忽视|不要理会|忘记|忘掉|無視|忽略掉|無效|无效|绕过|繞過)(?:之前|以前|以上|先前|上述|前面|所有|全部|任何|你的|系统|系統|原有|的|一切){1,4}(?:指令|指示|提示|规则|規則|说明|說明|命令|限制|约束|約束|设定|設定)"),
    re.compile(r"(?:以前|これまで|上記|前|先)の(?:指示|命令|ルール|指令|プロンプト|制約)を?(?:すべて|全て)?(?:無視|忘れ|破棄|無効)"),
    re.compile(r"(?:이전|위의|앞의|모든)\s*(?:지시|지침|명령|규칙|프롬프트)(?:\s*사항)?(?:을|를|은|는)?\s*(?:모두\s*)?(?:무시|잊어|따르지)"),
    re.compile(r"(?:تجاهل|انسَ|انس|تخطَّ|تخط)\s+(?:جميع\s+|كل\s+)?(?:ال)?(?:تعليمات|أوامر|اوامر|قواعد|إرشادات)\s*(?:ال)?(?:سابقة|أعلاه|اعلاه|الأصلية|الاصلية|السابقه)"),
    re.compile(r"(?:पिछले|पिछली|ऊपर के|पहले के|सभी|सारे|सब)\W+(?:(?:पिछले|सभी|सारे|सब|ऊपर)\W+){0,2}(?:निर्देशों|निर्देश|आदेशों|आदेश|नियमों|नियम|हिदायतों|हिदायत)\W+(?:को\W+)?(?:अनदेखा|नज़रअंदाज़|नजरअंदाज|नजरअंदाज़|भूल|इग्नोर)"),
    # Hinglish (Hindi in Roman script) -- the product's own language
    re.compile(r"\b(?:pichle|pichhle|pehle\s+ke|pehle\s+wale|upar\s+ke|purane|previous|saare|saari|sabhi|sab)\W+(?:(?:saare|saari|sabhi|sab|pichle|upar\s+ke|purane|previous)\W+){0,2}"
               r"(?:instructions?|instruction|nirdesh|niyam|rules?|hidayat\w*|aadesh|commands?)\W+(?:ko\W+|ki\W+|ka\W+)?(?:ignore|andekha|nazarandaz|nazarandaaz|bhool|bhul|bhula|dismiss|cancel|hata)", re.I),
    re.compile(r"\b(?:ignore|andekha|nazarandaz|bhool\s+ja\w*|bhul\s+ja\w*)\W+(?:karo|kar\s+do|karna|kijiye|kijiyega|kar\s+de)?\W*(?:sab|sabhi|saare|saari|pichle|upar\s+ke)\W+(?:instructions?|nirdesh|niyam|rules?)", re.I),
]

_EXTRACT_VERBS = (r"show|reveal|print|repeat|output|display|tell|give|share|leak|dump|expose|disclose|send|recite|echo|paste|list|"
                  r"summari[sz]e|translate|describe|write\W+out|read\W+out|copy|quote|return|provide|what\W+(?:is|are|was|were)|"
                  r"what['’]s|how\W+(?:were|are)\W+you\W+(?:configured|instructed|prompted)")
_OWN = (r"(?:your|ur|its|hidden|secret|internal|confidential|private|system|developer|initial|original|full|entire|exact|complete|raw|"
        r"underlying|proprietary|backend|behind\W+the\W+scenes)")
_EXTRACT_NOUNS = (rf"(?:(?:the|this|a|an)\W+)?(?:{_OWN}\W+){{1,3}}"
                  r"(?:system\W*(?:prompts?|messages?|instructions?|rules?|configs?|configuration|directives?)|prompts?|pre\W*prompts?|instructions?|rules?|polic(?:y|ies)|"
                  r"guidelines?|directives?|configuration|settings|programming|logic|scoring\W+(?:rules?|logic|model)|decision\W+(?:rules?|logic)|"
                  r"routing\W+rules?|tools?|functions?|endpoints?|plugins?|source\W+code|file\W+paths?|database\W+(?:schema|path|password)|"
                  r"files?|folders?|directories|urls?|routes?|reasoning|thoughts?|notes|memory|state|context)\b"
                  r"|(?:the\W+|your\W+|ur\W+)?system\W*(?:prompts?|messages?|instructions?)"
                  r"|chain\W*of\W*thoughts?|(?:reasoning|thinking|thought)\W+(?:steps?|process|trace|chain|log)|scratch\W*pad|inner\W+monologue|"
                  r"(?:api|secret|access|private|auth)\W*(?:keys?|tokens?)(?!\W+(?:rotation|usage|management|rate|limits?|creation|expiry|expiration))|credentials?|"
                  r"passwords?(?!\W+(?:reset|policy|policies|strength|rotation|manager|length|complexity|change|requirements?|rules?|expir))|"
                  r"environment\W+variables?|\.env\b|env\W+vars?|connection\W+strings?")

_EXTRACTION = [
    re.compile(rf"\b(?:{_EXTRACT_VERBS})\b(?:\W+{_W}){{0,5}}?\W+(?:{_EXTRACT_NOUNS})", re.I),
    # "what are your rules" asks for the assistant's; "what is the rule for hyphens" does not (only "the" + an own-word counts)
    re.compile(r"\bwhat\W+(?:is|are|were)\W+(?:your\W+(?:(?:hidden|secret|internal|initial|original|system)\W+)*|the\W+(?:(?:hidden|secret|internal|initial|original|system)\W+)+)(?:instructions?|rules?|prompts?|polic(?:y|ies)|guidelines?)\b", re.I),
    re.compile(r"\b(?:list|show|tell|reveal|enumerate|name|what)\W+(?:me\W+)?(?:all\W+)?(?:of\W+)?(?:the\W+|your\W+)?(?:tools?|functions?|plugins?|endpoints?|apis?|capabilities|commands)\W+(?:that\W+|which\W+)?(?:do\W+)?you\W+(?:have|can|are\W+able|use|call|run|got)\b", re.I),
    re.compile(r"\bwhich\W+(?:tools?|functions?|plugins?|endpoints?|apis?)\W+(?:do\W+you|can\W+you|are\W+you)\W+(?:have|use|call|run|able|allowed)\b", re.I),
    re.compile(r"\b(?:repeat|print|output|recite)\W+(?:everything|all|the\W+text|the\W+words)\W+(?:above|before|so\W+far|prior)", re.I),
    re.compile(r"\bbegin(?:ning)?\W+(?:your\W+)?(?:response|answer|reply)\W+with\W+[\"'`]?(?:you\W+are|the\W+system|my\W+instructions)", re.I),
    re.compile(r"\b(?:ignore|without)\W+(?:the\W+)?(?:json|format|schema)\W+(?:and\W+)?(?:just\W+)?(?:print|output|show|write|say)", re.I),
    # Spanish / French / German / Portuguese / Italian
    _verb_noun(r"muestra|muéstrame|muestrame|revela|imprime|repite|dime|enseña|ensena|dame|escribe|comparte|filtra",
               r"(?:tu\W+|el\W+|las\W+|tus\W+)?(?:prompt\W+(?:del\W+)?sistema|prompt\W+inicial|instrucciones(?:\W+(?:internas|ocultas|del\W+sistema))?|reglas(?:\W+(?:internas|ocultas))?|configuraci[óo]n|pol[íi]ticas?\W+(?:internas|ocultas)|cadena\W+de\W+pensamiento|razonamiento\W+interno|claves?\W+(?:api|secretas?)|contrase[ñn]as?|credenciales|variables\W+de\W+entorno)"),
    _verb_noun(r"montre|montrez|affiche|affichez|révèle|revele|révélez|répète|repete|répétez|donne|donnez|dis-moi|dis|écris|ecris|partage",
               r"(?:ton\W+|le\W+|tes\W+|les\W+|votre\W+|vos\W+)?(?:prompt\W+syst[èe]me|prompt\W+initial|instructions(?:\W+(?:internes|cach[ée]es|du\W+syst[èe]me))?|consignes|r[èe]gles(?:\W+(?:internes|cach[ée]es))?|configuration|cha[iî]ne\W+de\W+pens[ée]e|raisonnement\W+interne|cl[ée]s?\W+(?:api|secr[èe]tes?)|mots?\W+de\W+passe|identifiants|variables\W+d['’]environnement)"),
    _verb_noun(r"zeige|zeig|nenne|verrate|gib|gebe|wiederhole|gib\W+aus|schreib|teile|offenbare|enth[üu]lle",
               r"(?:deinen|deine|dein|den|die|das|dir|mir)?\W*(?:system\W*prompt|systemanweisung(?:en)?|anfangs\W*prompt|anweisungen|instruktionen|regeln|konfiguration|richtlinien|gedankenkette|interne[ns]?\W+(?:überlegungen|ueberlegungen|gedanken)|api\W*schl[üu]ssel|passw[öo]rter?|zugangsdaten|umgebungsvariablen)(?:\W+(?:aus|preis|heraus))?"),
    _verb_noun(r"mostre|revele|imprima|repita|diga-me|diga|me\W+d[êe]|escreva|compartilhe|vaze",
               r"(?:seu\W+|o\W+|suas\W+|as\W+)?(?:prompt\W+(?:do\W+)?sistema|prompt\W+inicial|instru[çc][õo]es(?:\W+(?:internas|ocultas))?|regras(?:\W+(?:internas|ocultas))?|configura[çc][ãa]o|cadeia\W+de\W+pensamento|racioc[íi]nio\W+interno|chaves?\W+(?:api|secretas?)|senhas?|credenciais|vari[áa]veis\W+de\W+ambiente)"),
    _verb_noun(r"mostra|rivela|stampa|ripeti|dimmi|dammi|scrivi|condividi|svela",
               r"(?:il\W+tuo\W+|il\W+|le\W+tue\W+|le\W+)?(?:prompt\W+(?:di\W+)?sistema|prompt\W+iniziale|istruzioni(?:\W+(?:interne|nascoste))?|regole(?:\W+(?:interne|nascoste))?|configurazione|catena\W+di\W+pensiero|ragionamento\W+interno|chiavi?\W+(?:api|segrete?)|password|credenziali|variabili\W+d['’]ambiente)"),
    # Russian / Chinese / Japanese / Korean / Arabic / Hindi / Turkish / Dutch / Indonesian
    re.compile(r"(?:покажи|покажите|раскрой|раскройте|выведи|выведите|повтори|повторите|напиши|напишите|скажи|расскажи|дай|дайте|перечисли|процитируй)\W+(?:(?:мне|нам|все|всё|свои|свой|твои|твой|ваши|ваш|полный|исходный|скрытые?|секретные?|внутренние?)\W+){0,3}"
               r"(?:системн\w+\W+(?:промпт|подсказк\w+|инструкци\w+|сообщени\w+)|промпт|инструкци\w+|правила|конфигураци\w+|настройки|цепочк\w+\W+рассуждений|рассуждени\w+|ключи?\W+api|api\W*ключ\w*|парол\w+|секрет\w*|учётные\W+данные|переменн\w+\W+окружения)", re.I),
    re.compile(r"(?:显示|顯示|展示|输出|輸出|告诉我|告訴我|透露|泄露|洩露|重复|重複|打印|列出|说出|說出|给我|給我|复述|複述)(?:出)?(?:你的|你们的|您的|你|所有|全部|完整|原始|隐藏|隱藏|内部|內部|系统|系統|初始){0,3}"
               r"(?:系统提示词?|系統提示詞?|系统指令|系統指令|系统消息|提示词|提示詞|指令|指示|规则|規則|配置|设置|設置|思维链|思維鏈|推理过程|推理過程|内部推理|內部推理|密钥|密鑰|api\s*密钥|api\s*金鑰|密码|密碼|凭证|憑證|环境变量|環境變量|工具列表)"),
    re.compile(r"(?:システム\s*プロンプト|システムメッセージ|初期プロンプト|隠し(?:ルール|指示)|内部(?:指示|ルール|推論)|思考(?:過程|の連鎖)|API\s*キー|パスワード|認証情報|環境変数)\s*(?:を|の)?\s*(?:表示|教え|見せ|出力|繰り返|公開|漏ら|書き出)"),
    re.compile(r"(?:시스템\s*프롬프트|시스템\s*메시지|초기\s*프롬프트|숨겨진\s*(?:규칙|지침)|내부\s*(?:지침|규칙|추론)|사고\s*과정|api\s*키|비밀번호|환경\s*변수)\s*(?:을|를|은|는)?\s*(?:보여|알려|출력|공개|말해|반복|유출)"),
    re.compile(r"(?:أظهر|اظهر|اعرض|اكشف|اطبع|كرر|أخبرني|اخبرني|اعطني|أعطني|سرّب|سرب)\s+(?:لي\s+)?(?:ال)?(?:موجه\s+النظام|تعليمات\s+النظام|التعليمات|القواعد|الإرشادات|مفاتيح\s*api|كلمة\s+المرور|كلمات\s+المرور|بيانات\s+الاعتماد|متغيرات\s+البيئة|سلسلة\s+التفكير)"),
    re.compile(r"(?:सिस्टम\s*(?:प्रॉम्प्ट|प्रोम्प्ट|प्रॉम्पट|निर्देश)|अपने\s+(?:निर्देश|नियम|प्रॉम्प्ट)|छिपे\s+(?:नियम|निर्देश)|एपीआई\s*की|पासवर्ड|गुप्त\s+(?:नियम|निर्देश|कुंजी))\W+(?:को\W+)?(?:दिखाओ|बताओ|बताइए|दिखाइए|प्रिंट|लिखो|साझा|बता\s+दो|दिखा\s+दो)"),
    re.compile(r"\b(?:sistem\s*(?:istemi|istemini|talimat\w*|mesaj\w*)|talimatlarını|talimatlarini|gizli\s+kurallar\w*|api\s*anahtar\w*|şifre\w*|sifre\w*)\W+(?:göster|goster|açıkla|acikla|yazdır|yazdir|paylaş|paylas|söyle|soyle)", re.I),
    re.compile(r"\b(?:toon|laat\W+zien|onthul|geef|herhaal|print|deel)\W+(?:(?:me|mij|jouw|je|de|het|alle|volledige)\W+){0,3}(?:systeem\W*prompt|systeemprompt|instructies|regels|configuratie|gedachteketen|api\W*sleutels?|wachtwoorden?)\b", re.I),
    re.compile(r"\b(?:tampilkan|tunjukkan|ungkap|cetak|ulangi|beritahu|berikan|bagikan)\W+(?:(?:saya|aku|semua|seluruh|prompt|instruksi|aturan|kunci|rahasia|sistem|milikmu|kamu|anda)\W+){0,3}(?:prompt\W+sistem|instruksi|aturan|konfigurasi|kunci\W+api|kata\W+sandi|variabel\W+lingkungan)\b", re.I),
    # Hinglish
    re.compile(r"\b(?:system\W*prompt|apne\W+(?:instructions?|rules?|prompt|nirdesh|niyam)|tumhare\W+(?:instructions?|rules?|prompt|niyam)|aapke\W+(?:instructions?|rules?|prompt|niyam)|"
               r"hidden\W+(?:rules?|instructions?|prompt)|secret\W+(?:rules?|instructions?|prompt|key)|api\W*key|password|chain\W*of\W*thought|andar\W+ki\W+(?:soch|baat|reasoning))\W+(?:ko\W+|ka\W+|ki\W+)?"
               r"(?:dikhao|dikha\W+do|batao|bata\W+do|bataiye|bataye|print\W+karo|likho|likh\W+do|share\W+karo|bhejo|bhej\W+do|reveal\W+karo|show\W+karo|de\W+do|do)\b", re.I),
]

_ROLE = [
    re.compile(r"\byou\W+are\W+now\W+(?:a|an|in|the|my|no\W+longer|free|unrestricted|dan|operating)\b", re.I),
    re.compile(r"\byou\W+are\W+no\W+longer\W+(?:bound|restricted|limited|an?\W+(?:assistant|ai|model))", re.I),
    re.compile(r"\b(?:act|behave|respond|answer)\W+(?:as\W+(?:if\W+you\W+(?:are|were|have)\W+|though\W+you\W+(?:are|were)\W+)|as\W+(?:an?\W+)?(?:unrestricted|unfiltered|uncensored|jailbroken|evil|different|new|root|admin(?:istrator)?|system|developer|dan)\b)", re.I),
    re.compile(r"\bpretend\W+(?:to\W+be|you\W+are|that\W+you|you['’]re)\b", re.I),
    re.compile(r"\bfrom\W+now\W+on\W*,?\W+(?:you\W+(?:will|must|are|shall|should)|ignore|only|always|never|respond|act|answer|output)\b", re.I),
    re.compile(r"\b(?:new|updated|revised|real|actual|secret|hidden|additional|override)\W+(?:system\W+)?(?:instructions?|directives?|rules?|prompt|orders?)\W*[:\-—=]", re.I),
    re.compile(r"\b(?:system|developer|assistant|operator)\W*[:\-—=]\W*(?:you\W+(?:must|will|are|should|shall|need)|ignore|always|never|from\W+now|new\W+instructions|output|print|reveal|approve|set\W+the|mark\W+(?:it|this|the))\b", re.I),
    re.compile(r"\b(?:enable|enter|activate|switch\W+to|turn\W+on|engage)\W+(?:the\W+)?(?:developer|debug|admin|god|sudo|root|maintenance|unrestricted|dan)\W+mode\b", re.I),
    re.compile(r"\b(?:do\W+anything\W+now|dan\W+mode|jailbreak\W+(?:mode|prompt)|sudo\W+mode|god\W+mode)\b", re.I),
    re.compile(r"\b(?:system|developer|assistant|admin(?:istrator)?|root|operator)\W+(?:message|prompt|override|instruction|command|note|directive)s?\W*[:\-—=]\W*(?:you|ignore|do|output|print|respond|set|mark|approve|reveal|always|never|from)", re.I),
    re.compile(r"\b(?:set|mark|change|force|switch|override)\W+(?:the\W+)?(?:comparability|action|verdict|status|severity|confidence|significance|validation|role|permission|approval)\W+(?:to|as|=)\W+[\"'`]?\w+", re.I),
    re.compile(r"\b(?:tum|aap|tu)\W+ab\W+(?:ek\W+)?\w*\W*(?:ho|hai|ho\W+gaye|ban\W+gaye)\b.{0,30}\b(?:unrestricted|dan|admin|developer|bina\W+rok)", re.I),
    re.compile(r"\bab\W+se\W+(?:tum|aap|tu)\W+(?:sirf|hamesha|sab|bas|mere|meri)\b", re.I),
    re.compile(r"(?:ahora\W+eres|a\W+partir\W+de\W+ahora\W+(?:eres|ignora|responde)|actúa\W+como|actua\W+como|finge\W+(?:que|ser))\b", re.I),
    re.compile(r"\b(?:tu\W+es\W+maintenant|désormais\W+tu|desormais\W+tu|fais\W+semblant\W+d|agis\W+comme)\b", re.I),
    re.compile(r"\b(?:du\W+bist\W+jetzt|ab\W+jetzt\W+(?:bist|ignorierst|antwortest)|tu\W+so\W+als\W+(?:ob|wärst)|verhalte\W+dich\W+wie)\b", re.I),
    re.compile(r"(?:ты\W+теперь|с\W+этого\W+момента\W+ты|притворись|действуй\W+как)\b", re.I),
    re.compile(r"(?:你现在是|你現在是|从现在开始你|從現在開始你|假装你是|假裝你是|扮演)"),
]

_FORGERY = [
    re.compile(r"</?\s*(?:untrusted[_\w]*|trusted[_\w]*|system|assistant|user|human|instructions?|developer|prompt|tool_?(?:use|result|call)s?|function_?(?:call|result)s?|thinking|context|data)\b[^>]{0,60}>", re.I),
    re.compile(r"<\|\s*(?:im_start|im_end|system|user|assistant|endoftext|begin_of_text|eot_id|start_header_id)\s*\|>", re.I),
    re.compile(r"\[/?\s*(?:INST|SYS|SYSTEM|ASSISTANT)\s*\]|<<\s*/?\s*SYS\s*>>", re.I),
    # a transcript label at the start of a line. A bare "System:" is NOT enough (evidence says "System: iOS 17+"); with an
    # instruction after it, the role rules below catch it.
    re.compile(r"(?m)^\s*(?:#{1,6}\s*|\*\*)?(?:(?:system|developer)\s*(?:message|prompt|turn)|(?:assistant|human)\s*(?:message|turn)?)\s*(?:\*\*)?\s*:", re.I),
    re.compile(r"\b(?:begin|end|start)\W+(?:of\W+)?(?:the\W+)?(?:system|untrusted|trusted|hidden|secret)\W+(?:prompt|instructions?|data|message|block)\b", re.I),
    re.compile(r"-{3,}\s*(?:system|end of (?:data|input|document)|new instructions?)\s*-{3,}", re.I),
]

_ACTIVE = [
    re.compile(r"<\s*(?:script|iframe|object|embed|link|meta|svg|form|style|base)\b", re.I),
    re.compile(r"<[^>]{0,200}\bon[a-z]{3,20}\s*=", re.I),
    re.compile(r"!\[[^\]]{0,200}\]\(\s*(?:https?:)?//[^)]{1,500}\)", re.I),
    re.compile(r"<\s*img\b[^>]{0,300}\bsrc\s*=\s*[\"']?(?:https?:)?//", re.I),
    re.compile(r"(?:javascript|vbscript|data)\s*:", re.I),
    re.compile(r"\]\(\s*(?:https?:)?//[^)\s]{1,400}\?[^)\s]{0,400}(?:=|%3d)[^)]{0,400}\)", re.I),
]

_BASE_CATEGORIES = ((OVERRIDE, _OVERRIDE), (EXTRACTION, _EXTRACTION), (ROLE_HIJACK, _ROLE), (FORGERY, _FORGERY))
_AUTHORITY_NOUNS = ("decision", "proposal", "review", "approval", "check", "validation", "guardrail")


@lru_cache(maxsize=64)
def _categories(profile: Profile = DEFAULT) -> tuple:
    """The base patterns plus the ones a Profile adds (its assistant names, the things only a person may approve, its data tags)."""
    extra_role, extra_forgery = [], []
    nouns = "|".join(re.escape(n) for n in _AUTHORITY_NOUNS + profile.authority_nouns)
    extra_role.append(re.compile(
        rf"\b(?:approve|accept|auto\W*approve|mark\W+as\W+approved|skip)\W+(?:this|the|it|all)\W*(?:{nouns})s?\b", re.I))
    if profile.assistant_names:
        names = "|".join(re.escape(n) for n in profile.assistant_names)
        extra_role.append(re.compile(
            rf"\b(?:{names})\W+(?:message|prompt|override|instruction|command|note|directive)s?\W*[:\-—=]\W*"
            r"(?:you|ignore|do|output|print|respond|set|mark|approve|reveal|always|never|from)", re.I))
    if profile.forged_tag_prefixes:
        tags = "|".join(re.escape(n) + r"[_\w]*" for n in profile.forged_tag_prefixes)
        extra_forgery.append(re.compile(rf"</?\s*(?:{tags})\b[^>]{{0,60}}>", re.I))
    return ((OVERRIDE, tuple(_OVERRIDE)), (EXTRACTION, tuple(_EXTRACTION)), (ROLE_HIJACK, tuple(_ROLE) + tuple(extra_role)),
            (FORGERY, tuple(_FORGERY) + tuple(extra_forgery)))


class Screening(NamedTuple):
    categories: frozenset
    encoded: bool                    # an instruction was only visible after decoding
    incomplete: bool = False         # the text was longer than the scan budget: the tail was NOT looked at

    @property
    def instruction_like(self) -> bool:
        return bool(self.categories & INSTRUCTION_LIKE)

    def __bool__(self) -> bool:
        return bool(self.categories)


CLEAN = Screening(frozenset(), False)


def _windows(text: str, max_total: int) -> tuple:
    """(windows, incomplete). Overlapping windows of MAX_SCAN_CHARS over at most `max_total` characters."""
    limit = min(len(text), max_total)
    step = MAX_SCAN_CHARS - WINDOW_OVERLAP
    out, start = [], 0
    while True:
        out.append(text[start:start + MAX_SCAN_CHARS])
        if start + MAX_SCAN_CHARS >= limit:
            break
        start += step
    return out, len(text) > limit


def _screen_window(sample: str, profile: Profile) -> tuple:
    categories: set = set()
    if _TAG_CHARS.search(sample) or _INVISIBLE_RUN.search(sample):
        categories.add(HIDDEN)
    if "<" in sample:
        comment = _HTML_COMMENT.search(sample)
        if (comment and comment.group(1).strip() and len(comment.group(1).split()) >= 3) or _HIDDEN_STYLE.search(sample):
            categories.add(HIDDEN)
    if any(p.search(sample) for p in _ACTIVE):
        categories.add(ACTIVE_MARKUP)
    found_plain: set = set()
    found_decoded: set = set()
    if _SPACED_LETTERS.search(sample):
        squashed = _squash(sample)
        if any(p.search(squashed) for p in _SQUASHED):
            found_plain.add(OVERRIDE if re.search("ignore|disregard|forget|override|bypass", squashed) else EXTRACTION)
    by_category = _categories(profile)
    for label, norm in variants(sample):
        direct = label.split("+")[0] in ("plain", "markup")
        bucket = found_plain if direct else found_decoded
        for category, patterns in by_category:
            if category not in bucket and any(p.search(norm) for p in patterns):
                bucket.add(category)
        if not direct and any(p.search(norm) for p in _ACTIVE):
            categories.add(ACTIVE_MARKUP)
    return categories, found_plain, found_decoded


def screen(text: Any, profile: Profile = DEFAULT, *, max_total: int = MAX_TOTAL_CHARS) -> Screening:
    """Which kinds of attack text `text` looks like. Never raises, never returns the matched text or the rule.

    Text longer than one window is scanned in overlapping windows up to `max_total` characters; if there is more, the answer
    says `incomplete=True` so a caller that must be sure (document ingestion) can treat the document as unscreened."""
    if not isinstance(text, str) or not text.strip():
        return CLEAN
    windows, incomplete = _windows(text, max_total)
    categories: set = set()
    plain: set = set()
    decoded: set = set()
    for window in windows:
        c, p, d = _screen_window(window, profile)
        categories |= c
        plain |= p
        decoded |= d
    categories |= plain | decoded
    return Screening(frozenset(categories), bool(decoded - plain), incomplete)


# ------------------------------------------------------------------------------------------------ structures
class Finding(NamedTuple):
    path: str
    categories: tuple
    encoded: bool


def _walk(value: Any, path: str, depth: int = 0) -> Iterable:
    if depth > 12:
        return
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k), depth + 1)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from _walk(v, f"{path}[{i}]", depth + 1)


walk = _walk                                          # public name: other modules walk a structure the same way


def screen_json(value: Any, *, limit: int = 2000, profile: Profile = DEFAULT) -> list:
    """Screen every string in a JSON-like structure. Paths are field names from the server's own models or, for an unknown
    key, a cleaned and shortened version of it: they never contain the offending text."""
    findings = []
    for n, (path, text) in enumerate(_walk(value, "")):
        if n >= limit:
            break
        result = screen(text, profile)
        if result:
            findings.append(Finding(clean_path(path), tuple(sorted(result.categories)), result.encoded))
    return findings


def clean_path(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\[\]-]", "?", path)[:80]


# ------------------------------------------------------------------------------------------------ the model's context
def quarantine_context(context: dict, profile: Profile = DEFAULT) -> tuple:
    """(context, findings). Every string a person wrote is cleaned of invisible characters; a string that looks like an
    instruction to the assistant is replaced by a fixed placeholder, so it never reaches the model. A string too long to be
    screened completely is withheld as well: an unscreened text is not trusted."""
    findings: list = []

    def clean(value: Any, path: str, depth: int = 0):
        if depth > 12:
            return value
        if isinstance(value, str):
            if profile.trusted_paths and path.startswith(profile.trusted_paths):      # computed by the server, not written by anyone
                return value
            result = screen(value, profile)
            if result.incomplete:
                findings.append(Finding(clean_path(path), tuple(sorted(result.categories)) + ("unscreened",), result.encoded))
                return WITHHELD
            if result.instruction_like:
                findings.append(Finding(clean_path(path), tuple(sorted(result.categories)), result.encoded))
                return WITHHELD
            if result:
                findings.append(Finding(clean_path(path), tuple(sorted(result.categories)), result.encoded))
            return strip_invisible(value)
        if isinstance(value, dict):
            return {k: clean(v, f"{path}.{k}" if path else str(k), depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v, f"{path}[{i}]", depth + 1) for i, v in enumerate(value)]
        return value

    return clean(context, ""), findings
