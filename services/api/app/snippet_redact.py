"""B6: the API's second line of defence for search snippets (the engine redacts first: src/snippet-redact.js in the engine repo, whose rules
this file mirrors). Pure string functions: no I/O, no logging, never raises.

  absolute container paths   /data/…  /app/…  /tmp/…  (and the other usual roots), file:///…, ~/…        -> "…"
  secret-looking material    Bearer/Basic/Token credentials, sk-/ghp_/github_pat_/xox*/AKIA/AIza/JWT/private keys,
                             NAME=value or NAME: value where NAME is sensitive (key, token, secret, password, كلمة السر…),
                             "api_key": "…", URLs carrying user:pass@ (up to the LAST @), 24+ character hex and
                             32+ character base64 runs (UUIDs are kept)                                    -> "•••"

Cost: only the first MAX_REDACT_CHARS characters are looked at, and every pattern is linear or bounded in them (bounded repetition, no
nested unbounded quantifiers; assignments are found token by token), so no input can make this slow (tests: 200 KB adversarial inputs).

`safe_snippet()` is what a result may carry to the browser: redacted, control characters out, at most 300 characters, and None when
nothing worth showing is left (a snippet reduced to "…" / "•••" / punctuation).
"""
from __future__ import annotations

import re

PATH_MARK = "…"
SECRET_MARK = "•••"
MAX_SNIPPET = 300
MAX_REDACT_CHARS = 4096
_PATH_ROOTS = "data|app|tmp|home|root|var|etc|opt|usr|mnt|srv|proc|run|workspace|openclaw"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
# zero-width / bidi control characters that can hide a pattern (U+200C..U+200F stay: they occur in Arabic and Persian text)
_INVISIBLE = re.compile("[­​⁠-⁤‪-‮⁦-⁩﻿]")

# scheme://user:pass@host -> scheme://•••@host. The password may contain "@": it runs to the LAST "@" before the host (every repetition bounded)
_URL_CREDS = re.compile(r"\b([a-z][a-z0-9+.-]{1,15}://)[^\s/@:\"'<>]{1,128}:[^\s/\"'<>]{0,128}@", re.I)
_KEY_SHAPES = tuple(re.compile(p) for p in (
    r"\bsk-[A-Za-z0-9_-]{8,}",
    r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{8,}",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bglpat-[A-Za-z0-9_-]{16,}",
    r"\bxox[abeoprs]-[A-Za-z0-9-]{8,}",
    r"\bnpm_[A-Za-z0-9]{30,}",
    r"\bhf_[A-Za-z0-9]{30,}",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\bAIza[0-9A-Za-z_-]{30,}",
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}",
    r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]{0,30}PRIVATE KEY-----|$)",
))

# ---- NAME=value / NAME: value, found token by token (a match over short word tokens is linear: no pattern starts at every character of a run)
_TOKEN = re.compile(r"[\w.-]{1,64}")
_SEP_ANY = re.compile(r"\s{0,8}[=:]\s{0,8}")
_VALUE = re.compile(r"\"[^\"]{0,512}\"|'[^']{0,512}'|[^\s,;&\"'<>]{1,512}")
_DIGEST_VALUE = re.compile(r"[^\r\n]{1,512}")
_SCHEME = re.compile(r"(?:Token|Bearer|Basic|Digest|Negotiate|ApiKey)\s{1,8}(?=\S)", re.I)
# "=": the name only has to CONTAIN one of these (OPENAI_API_KEY, db_password, clientSecret); ":" needs the sensitive word to END the name
_EQ_NAME = re.compile(r"key|token|secret|passw(?:or)?d|pwd|credential|authorization|^auth\Z|[_.-]auth\Z|السر|المرور|مفتاح|المفتاح|رمز|الرمز|توكن", re.I)
_COLON_NAME = re.compile(r"(?:^|[_.-])(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|authorization|auth|credentials?)\Z"
                         r"|^(?:السر|المرور|مفتاح|المفتاح|رمز|الرمز|توكن)\Z", re.I)
_AUTHORIZATION = re.compile(r"^authorization\Z", re.I)
_DIGEST = re.compile(r"^digest", re.I)
# two-word names: "api key: x", "private key = x"
_TWO_WORD = re.compile(r"\b((?:api|private|secret|access)\s{1,3}key\s{0,3}[:=]\s{0,3})(\"[^\"]{0,512}\"|'[^']{0,512}'|[^\s,;&\"'<>]{1,512})", re.I)
# "name": "value" JSON pairs (bounded)
_JSON_PAIR = re.compile(r"(\"([A-Za-z0-9_.-]{1,64})\"\s{0,3}:\s{0,3})(\"[^\"]{0,512}\"|'[^']{0,512}')")
# Authorization schemes outside a NAME: ("Bearer abc…"); only something that LOOKS like a credential counts
_AUTH = re.compile(r"\b(Bearer|Basic)(\s{1,8})([A-Za-z0-9._~+/=-]{8,512})", re.I)
_FILE_URL = re.compile(r"\bfile:///[^\s\"'<>)\]}]{0,512}", re.I)
# paths under the usual container roots after ANY character that is not a letter, digit, "/", "." or "-" (or the start): "path:/data/x",
# "ملف:/data/x", "a>/app/x", "،/data/x", a quote or arrow before it (the check is on the previous character, see _path)
_PATH = re.compile(rf"/(?:{_PATH_ROOTS})/[^\s\"'`<>)\]}},;]{{0,512}}", re.I)
_HOME_PATH = re.compile(r"~/[^\s\"'`<>)\]},;]{1,512}")
_LONG_RUN = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")
_HEX = re.compile(r"^[0-9a-fA-F]+$")


def _looks_like_credential(t: str) -> bool:
    return len(t) >= 24 or bool(re.search(r"[0-9]", t)) or bool(re.search(r"[._~+/=-]", t)) or (bool(re.search(r"[a-z]", t)) and bool(re.search(r"[A-Z]", t)))


def _long_run(m: re.Match[str]) -> str:
    run = m.group(0)
    if _UUID.match(run):
        return run
    core = run.rstrip("=")
    if _HEX.match(core):
        return SECRET_MARK  # 24+ hex characters
    return SECRET_MARK if len(core) >= 32 and re.search(r"[0-9]", core) and re.search(r"[A-Za-z]", core) else run


def _assignments(text: str) -> str:
    out: list[str] = []
    last = 0
    for m in _TOKEN.finditer(text):
        name, end = m.group(0), m.end()
        if m.start() < last or (not _EQ_NAME.search(name) and not _COLON_NAME.search(name)):
            continue
        sep = _SEP_ANY.match(text, end)
        if not sep:
            continue
        if ":" in sep.group(0):
            if not _COLON_NAME.search(name):
                continue
        elif not _EQ_NAME.search(name):
            continue
        at = end + len(sep.group(0))
        scheme = ""
        if _AUTHORIZATION.match(name):
            sm = _SCHEME.match(text, at)
            if sm:
                scheme = sm.group(0)
                at += len(scheme)
        v = (_DIGEST_VALUE if _DIGEST.match(scheme) else _VALUE).match(text, at)  # Digest parameters run to the end of the line
        if not v:
            continue
        out.append(text[last:at] + SECRET_MARK)
        last = at + len(v.group(0))
    out.append(text[last:])
    return "".join(out)


def _path(m: re.Match[str]) -> str:
    s = m.start()
    prev = m.string[s - 1] if s > 0 else ""
    return m.group(0) if prev and (prev.isalnum() or prev in "/.-") else PATH_MARK


def redact(text: object) -> str:
    """Container paths -> "…", secret-looking material -> "•••". Looks at the first MAX_REDACT_CHARS characters only. Idempotent.
    A failure shows nothing ("")."""
    t = text[:MAX_REDACT_CHARS] if isinstance(text, str) else ""
    try:
        t = _INVISIBLE.sub("", t).replace("／", "/")
        t = _URL_CREDS.sub(lambda m: f"{m.group(1)}{SECRET_MARK}@", t)
        for rx in _KEY_SHAPES:
            t = rx.sub(SECRET_MARK, t)
        t = _JSON_PAIR.sub(lambda m: f'{m.group(1)}"{SECRET_MARK}"' if _EQ_NAME.search(m.group(2)) else m.group(0), t)
        t = _assignments(t)
        t = _TWO_WORD.sub(lambda m: f"{m.group(1)}{SECRET_MARK}", t)
        t = _AUTH.sub(lambda m: f"{m.group(1)}{m.group(2)}{SECRET_MARK}" if _looks_like_credential(m.group(3)) else m.group(0), t)
        t = _FILE_URL.sub(PATH_MARK, t)
        t = _HOME_PATH.sub(_path, t)  # before the roots: "~/openclaw/x" is one path, not "~" + "/openclaw/x"
        t = _PATH.sub(_path, t)
        t = _LONG_RUN.sub(_long_run, t)
    except Exception:  # noqa: BLE001 - a pattern that cannot run fails closed: nothing is shown
        return ""
    return t


def has_content(text: str) -> bool:
    """Does the text still say something (a letter or a digit, once the marks are taken out)?"""
    return any(ch.isalnum() for ch in text.replace(PATH_MARK, "").replace("•", ""))


def safe_snippet(raw: object, cap: int = MAX_SNIPPET) -> str | None:
    """The only form of a snippet that may leave this API: the first MAX_REDACT_CHARS characters, redacted (BEFORE the cut, so a secret
    split by the length cap cannot survive as a fragment), control characters removed, cut to `cap`, redacted again, trimmed; None when
    nothing worth showing is left."""
    if not isinstance(raw, str):
        return None
    cleaned = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in redact(raw))
    cleaned = " ".join(cleaned.split())
    out = redact(cleaned[:cap]).strip()[:cap]
    return out if has_content(out) else None
