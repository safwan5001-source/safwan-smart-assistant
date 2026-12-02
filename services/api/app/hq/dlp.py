"""Text hygiene and leak / secret scanning for the agent-written text that the CP tools store (grant-request reasons, artifacts, notes).

Pure functions (tests/test_hq_cp_tools.py exercises them without a database):

  * HIDDEN characters (`hidden_characters`): control characters (except TAB / LF / CR), U+2028/2029, surrogates, private use, every
    UNASSIGNED code point (category Cn, so a code point a newer Unicode assigns later is refused today too), the WHOLE
    Default_Ignorable_Code_Point property (soft hyphen, bidi marks and overrides, word joiner, invisible operators, variation
    selectors, the tag block U+E0000..E0FFF, BOM, Hangul fillers, ...) and every other format (Cf) character. The only exceptions
    are ZWNJ / ZWJ, and only BETWEEN two letters of a joining script (Arabic, Syriac, N'Ko, Mongolian, the Indic scripts), where they
    are real typography; anywhere else they are a way to hide or split a token and are refused.
  * a DETECTION VIEW (`detection_view`) that the secret and leak scans run on in addition to the raw text: NFKC (full-width and
    compatibility forms), every invisible / ignorable character removed, combining marks removed (accents, Arabic harakat), Arabic
    letters folded (alef forms, alef maqsura, ta marbuta, tatweel), every Unicode decimal digit mapped to ASCII, and Cyrillic / Greek
    look-alike letters folded to Latin. Same folding as the engine plugin's DLP (plugins/basht-hq/lib/vendor/hq-dlp.mjs).
  * SECRETS (`secret_findings`): credentials that must never be written into a task artifact or a note.
  * LEAKS (`leak_findings_for`): the SAME detector the knowledge import uses (app/hq/knowledge_import.leak_findings).

The scans are heuristics. They reduce accidents and copy-paste leaks; they are not a boundary against an agent that wants to
exfiltrate (an agent can still encode around them), which is why the API counts every refusal (hq.dlp_gate) and answers all of them
with one generic code: a refusal must not tell the caller WHICH detector fired, least of all that a name belongs to another tenant.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from . import knowledge_import as kimport

# Default_Ignorable_Code_Point (DerivedCoreProperties.txt), whole ranges including their unassigned members
_DEFAULT_IGNORABLE = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
                      (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
                      (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))
# scripts whose letters join, where ZWNJ / ZWJ are real typography: Arabic (+ supplements, presentation forms), Syriac, N'Ko,
# Mongolian, and the Indic scripts (virama + ZWJ / ZWNJ)
_JOINING_SCRIPTS = ((0x0600, 0x06FF), (0x0700, 0x074F), (0x0750, 0x077F), (0x07C0, 0x07FF), (0x08A0, 0x08FF), (0x0900, 0x0DFF),
                    (0x1800, 0x18AF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFC))
_ZW = ("‌", "‍")


def _in(o: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(a <= o <= b for a, b in ranges)


def is_ignorable(ch: str) -> bool:
    return _in(ord(ch), _DEFAULT_IGNORABLE)


def _joins(ch: str) -> bool:
    return unicodedata.category(ch)[0] in ("L", "M") and _in(ord(ch), _JOINING_SCRIPTS)


def hidden_characters(text: str) -> list[str]:
    """Code points of `text` that are refused (empty list = clean). TAB, LF and CR are allowed."""
    out: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        if ch in ("\t", "\n", "\r"):
            continue
        if ch in _ZW:
            if i > 0 and i + 1 < n and _joins(text[i - 1]) and _joins(text[i + 1]):
                continue
            out.append(f"U+{ord(ch):04X}")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn") or is_ignorable(ch):
            out.append(f"U+{ord(ch):04X}")
    return out


def clean_line(text: str) -> str:
    """NFKC, runs of whitespace collapsed to one space, trimmed (reasons, titles). Hidden characters are refused BEFORE this."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


# Cyrillic / Greek letters that look like Latin ones (the engine's HOMOGLYPHS table); folding can only make a pattern match
_HOMOGLYPHS = {
    "А": "A", "В": "B", "С": "C", "Е": "E", "Н": "H", "І": "I", "Ј": "J", "К": "K", "М": "M", "О": "O", "Р": "P", "Ѕ": "S", "Т": "T",
    "Х": "X", "У": "Y", "Ү": "Y", "Ԁ": "D", "Ԛ": "Q", "Ԝ": "W",
    "а": "a", "в": "b", "с": "c", "е": "e", "һ": "h", "і": "i", "ј": "j", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "ѕ": "s",
    "т": "t", "х": "x", "у": "y", "ԁ": "d", "ԛ": "q", "ԝ": "w", "ӏ": "l",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y",
    "Χ": "X", "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x",
}
_HOMOGLYPH_TABLE = str.maketrans(_HOMOGLYPHS)
_ARABIC_FOLD = str.maketrans({"آ": "ا", "أ": "ا", "إ": "ا", "ٱ": "ا", "ى": "ي",
                              "ة": "ه", "ـ": None})


def detection_view(text: str) -> str:
    """The text as a detector should see it (case is kept: secret patterns are case-sensitive). See the module docstring."""
    s = unicodedata.normalize("NFKC", text)
    s = "".join(c for c in s if not is_ignorable(c) and unicodedata.category(c) not in ("Cf", "Cc") or c in ("\t", "\n", "\r"))
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if unicodedata.category(c) not in ("Mn", "Me"))
    s = unicodedata.normalize("NFKC", s).translate(_ARABIC_FOLD)
    s = "".join(str(unicodedata.decimal(c)) if unicodedata.category(c) == "Nd" else c for c in s) if any(
        c > "\x7f" and unicodedata.category(c) == "Nd" for c in s) else s
    return s.translate(_HOMOGLYPH_TABLE)


_SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    "aws_access_key": re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA)[A-Z0-9]{16}(?![A-Z0-9])"),
    "github_token": re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    "slack_token": re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}"),
    "api_key_sk": re.compile(r"(?<![A-Za-z0-9])(?:sk|rk|pk)[-_](?:live|test|ant|proj|or)?[-_]?[A-Za-z0-9_-]{24,}"),
    "google_api_key": re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),
    "jwt": re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "bearer_header": re.compile(r"(?i)\b(?:authorization\s*[:=]\s*)?bearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    "credential_url": re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{1,64}:[^\s/@]{3,}@[^\s/]+"),
    "secret_assignment": re.compile(r"(?i)\b(?:api[_ -]?key|apikey|secret|client[_ -]?secret|access[_ -]?token|auth[_ -]?token|refresh[_ -]?token|"
                                    r"password|passwd|pwd|private[_ -]?key|token)\b[\"']?\s*[:=]\s*[\"']?(?!\s)[A-Za-z0-9_\-+/=.!@#$%^&*]{10,}"),
}


def secret_findings(text: str) -> list[str]:
    """Kinds of secret found in `text` (never the value), on the raw text and on its detection view."""
    views = {text, detection_view(text)}
    return sorted({kind for kind, rx in _SECRET_PATTERNS.items() if any(rx.search(v) for v in views)})


def leak_findings_for(tenant: str, fields: dict[str, str], reference: dict[str, Any]) -> list[dict]:
    """The knowledge-import leak check, over named text fields written INSIDE `tenant` (a tenant-scoped record: the tenant's own
    identifiers are fine; another tenant's, a canary and personal identifier shapes are not), on the raw text AND on the detection
    view (so a full-width, Cyrillic-look-alike or invisibly split name is still the name). `reference` is hq.dlp_reference().
    The result names the field and the kind only; callers must not turn it into a response that distinguishes the kinds."""
    rec = {"scope_kind": "tenant", "tenant_id": tenant, "domain": "", "title": "", "body": "", "source": ""}
    found: list[dict] = []
    for name, value in fields.items():
        for candidate in {value, detection_view(value)}:
            for f in kimport.leak_findings([{**rec, "body": candidate}], reference["tenants"], reference["markers"]):
                item = {"field": name, "kind": f["kind"]}
                if item not in found:
                    found.append(item)
    return found
