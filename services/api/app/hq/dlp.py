"""Text hygiene and leak / secret scanning for the agent-written text that the CP tools store (grant-request reasons, artifacts, notes).

Two layers, both pure functions (tests/test_hq_cp_tools.py exercises them without a database):

  * HIDDEN characters: control characters (except TAB / LF / CR), U+2028/2029, every Unicode format (Cf) character except ZWNJ / ZWJ
    (real Arabic / Persian typography), and the default-ignorable code points that are not Cf (CGJ, Hangul fillers, variation
    selectors, Mongolian free variation selectors ...). Same rule as the engine plugin's HIDDEN set (plugins/basht-hq/lib/cp-tools.mjs),
    so a text the plugin lets through is never refused here for a different reason, and a hidden / direction-forcing character
    can never be smuggled past a reviewer through the stored text.
  * SECRETS: credentials that must never be written into a task artifact or a note (private keys, cloud / SaaS / source-host tokens,
    JWTs, bearer headers, password-looking assignments, connection strings with a password). Heuristic by nature (it reduces
    accidents and copy-paste leaks, it is not a boundary against an agent that wants to exfiltrate: see the design doc, threats).
  * LEAKS: the SAME detector the knowledge import uses (app/hq/knowledge_import.leak_findings): another tenant's id / display name /
    owner-registered identifier, canaries, and the built-in Saudi identifier shapes. Findings never echo the matched value, and for an
    AGENT never name the foreign tenant either (that would be an existence oracle across tenants).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from . import knowledge_import as kimport

_ALLOWED_CF = {"‌", "‍"}   # ZWNJ / ZWJ
_IGNORABLE_NON_CF = {"͏", "ᅟ", "ᅠ", "឴", "឵", "ㅤ", "ﾠ"}
_IGNORABLE_RANGES = ((0x180B, 0x180D), (0x180F, 0x180F), (0xFE00, 0xFE0F), (0x1D173, 0x1D17A), (0xE0100, 0xE01EF), (0xFFF0, 0xFFF8))


def hidden_characters(text: str) -> list[str]:
    """Code points of `text` that are refused (empty list = clean). TAB, LF and CR are allowed."""
    out: list[str] = []
    for ch in text:
        if ch in ("\t", "\n", "\r"):
            continue
        cat = unicodedata.category(ch)
        o = ord(ch)
        if cat in ("Cc", "Zl", "Zp", "Cs", "Co") or (cat == "Cf" and ch not in _ALLOWED_CF) or ch in _IGNORABLE_NON_CF \
                or any(a <= o <= b for a, b in _IGNORABLE_RANGES):
            out.append(f"U+{o:04X}")
    return out


def clean_line(text: str) -> str:
    """NFKC, runs of whitespace collapsed to one space, trimmed (reasons, titles). Hidden characters are refused BEFORE this."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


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
    """Kinds of secret found in `text` (never the value). Also looks at the NFKC form so full-width look-alikes do not hide one."""
    views = {text, unicodedata.normalize("NFKC", text)}
    return sorted({kind for kind, rx in _SECRET_PATTERNS.items() if any(rx.search(v) for v in views)})


def leak_findings_for(tenant: str, fields: dict[str, str], reference: dict[str, Any], *, reveal_tenants: bool = False) -> list[dict]:
    """The knowledge-import leak check, over named text fields written INSIDE `tenant` (a tenant-scoped record: the tenant's own
    identifiers are fine; another tenant's, a canary and personal identifier shapes are not). `reference` is hq.dlp_reference()."""
    rec = {"scope_kind": "tenant", "tenant_id": tenant, "domain": "", "title": "", "body": "", "source": ""}
    found: list[dict] = []
    # leak_findings checks title / body / source / domain: run each named field through `body` so the finding names OUR field
    for name, value in fields.items():
        for f in kimport.leak_findings([{**rec, "body": value}], reference["tenants"], reference["markers"]):
            item = {"field": name, "kind": f["kind"]}
            if reveal_tenants and "tenant_id" in f:
                item["tenant_id"] = f["tenant_id"]
            if item not in found:
                found.append(item)
    return found
