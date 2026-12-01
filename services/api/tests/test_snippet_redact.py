"""B6: the API's second sanitiser for search snippets (app/snippet_redact.py): container paths and secret-looking material never reach
the browser. Pure functions: case tables, idempotence, the length cap."""
from __future__ import annotations

import time

import pytest

from app import snippet_redact
from app.snippet_redact import MAX_SNIPPET, PATH_MARK, SECRET_MARK, has_content, redact, safe_snippet


@pytest.mark.parametrize("raw,want", [
    ("see /data/workspace/notes.md now", f"see {PATH_MARK} now"),
    ("file at /app/src/index.js", f"file at {PATH_MARK}"),
    ("(/tmp/x.log)", f"({PATH_MARK})"),
    ('"/var/lib/secret.txt"', f'"{PATH_MARK}"'),
    ("path=/etc/passwd", f"path={PATH_MARK}"),
    ("file:///data/openclaw.json ok", f"{PATH_MARK} ok"),
    ("cat ~/openclaw/config.json", f"cat {PATH_MARK}"),
    ("/data/a /app/b", f"{PATH_MARK} {PATH_MARK}"),
    ("المسار /data/ملف.txt هنا", f"المسار {PATH_MARK} هنا"),
])
def test_container_paths_are_hidden(raw, want):
    assert redact(raw) == want


@pytest.mark.parametrize("raw", [
    "key sk-ant-api03-abcdefghijklmnop1234", "sk-proj-AbCdEfGhIjKlMnOp", "sk_live_abcdefgh12345678", "ghp_" + "a" * 36,
    "github_pat_" + "A1b2" * 10, "glpat-abcdefghijklmnopqrstu", "xoxb-1234567890-abcdef", "AKIA" + "ABCDEFGHIJKLMNOP", "AIza" + "x" * 35,
    "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0In0.abcdefghijk", "npm_" + "a" * 36,
    "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEow...\n-----END RSA " + "PRIVATE KEY-----",
    "Authorization: Bearer abc123.def456-ghi789", "Basic dXNlcjpwYXNzd29yZA==",
    "OPENAI_API_KEY=sk-live-whatever", "export DB_PASSWORD='hunter2 hunter2'", "api_key = abcd", '"api_key": "abcdef"',
    "https://user:pa55@example.com/x", "A" * 20 + "0123456789abcdefghij0123456789", "0123456789abcdef" * 4,
])
def test_secret_looking_material_is_hidden(raw):
    out = redact(raw)
    assert SECRET_MARK in out
    for leak in ("sk-ant", "sk-proj", "ghp_a", "AKIAABC", "eyJhbGci", "hunter2", "dXNlcjpw", "abc123.def456", "pa55", "BEGIN RSA", "MIIEow", "abcdef\""):
        assert leak not in out, (raw, out)


@pytest.mark.parametrize("raw", [
    "ordinary Arabic text: فاتورة الكهرباء لشهر نوفمبر", "Basic authentication is a scheme", "the key to success", "a token of thanks",
    "see 6c656761-6379-4000-8000-000000000000 here",          # a UUID is not a secret
    "https://example.com/page", "http://example.com:8080/a/b", "email me at a@b.com", "path/to/file and a/b/c",
    "كلمة السر هي الأهم", "use sk- as a prefix",
])
def test_ordinary_text_is_left_alone(raw):
    assert redact(raw) == raw


def test_redaction_is_idempotent():
    raw = "k sk-ant-api03-abcdefghijklmnop1234 at /data/x and Bearer abcdefgh12345 OPENAI_KEY=zz"
    once = redact(raw)
    assert redact(once) == once and "sk-ant" not in once and "/data" not in once


def test_redact_never_raises_on_odd_input():
    for v in (None, 5, b"x", [], "", "\x00\x01", "x" * 100_000):
        assert isinstance(redact(v), str)


# ── safe_snippet ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_safe_snippet_caps_the_length_and_removes_controls():
    out = safe_snippet("a\x00b\x07c\n" + "x" * 1000)
    assert out is not None and len(out) <= MAX_SNIPPET == 300 and "\x00" not in out and "\x07" not in out and "\n" not in out
    assert safe_snippet("  " + "ك" * 500 + "  ") == "ك" * 300


def test_a_secret_cut_by_the_length_cap_cannot_survive_as_a_fragment():
    secret = "sk-ant-api03-" + "Ab1" * 20
    raw = "x" * (MAX_SNIPPET - 12) + " " + secret          # the cap would cut the key in the middle
    out = safe_snippet(raw)
    assert out is not None and "sk-ant" not in out and "api03" not in out and SECRET_MARK in out
    assert len(out) <= MAX_SNIPPET


@pytest.mark.parametrize("raw", [None, 5, [], {}, "", "   ", "/data/x", "sk-ant-api03-abcdefghijklmnop1234", "…", "•••", "!!! ???"])
def test_nothing_worth_showing_is_none(raw):
    assert safe_snippet(raw) is None


def test_has_content():
    assert has_content("abc") and has_content("٣") and has_content("ا") and not has_content("…•••") and not has_content(" ,.")


def test_text_around_a_redaction_is_kept():
    out = safe_snippet("الفاتورة محفوظة في /data/files/inv.pdf ومرفقة")
    assert out == f"الفاتورة محفوظة في {PATH_MARK} ومرفقة"


# ── B6 review: bypasses closed ────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,leak", [
    ("ملف:/data/openclaw/secrets.json", "/data"), ("path:/app/src/x.js", "/app"), ("المسار،/data/x.json", "/data"),
    ("see “/data/x” ok", "/data"), ("a→/app/x", "/app"), ("x|/root/y", "/root"), ("a>/tmp/z", "/tmp"),
    ("a \u200b/data/x", "/data"), ("ملف: \u200b\u200b/data/y", "/data"), ("x \uff0fdata\uff0fx y", "data/"),
])
def test_a_path_after_any_non_word_character_is_hidden(raw, leak):
    assert leak not in redact(raw), redact(raw)


@pytest.mark.parametrize("raw", ["/data/a", "(/data/a)", "x /data/a", "a./data/x", "a-/data/x", "a/data/x", "abc/app/x", "http://example.com/data/x"])
def test_a_path_glued_to_a_word_is_a_url_or_relative_path_and_stays_or_goes_consistently(raw):
    out = redact(raw)
    assert redact(out) == out  # whatever the rule says, it is stable


@pytest.mark.parametrize("raw,leak", [
    ("password: Hunter2xyz", "Hunter2xyz"), ("api_key: abcdEF12", "abcdEF12"), ("Authorization: Token abcDEF123456", "abcDEF123456"),
    ("Authorization: Bearer abc.def-ghi", "abc.def"), ("authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("كلمة السر: Hunter2xyz", "Hunter2xyz"), ("كلمة المرور = Hunter2xyz", "Hunter2xyz"), ("مفتاح: abc123XYZ", "abc123XYZ"),
    ("رمز: abc123XYZ", "abc123XYZ"), ("توكن: abc123XYZ", "abc123XYZ"), ("السر: abc123XYZ", "abc123XYZ"),
    ("db_password: s3cretValue", "s3cretValue"), ("client.secret: s3cretValue", "s3cretValue"), ("api key: s3cretValue", "s3cretValue"),
    ("private key = s3cretValue", "s3cretValue"), ("PASSWORD=abc", "abc"),
])
def test_name_colon_value_for_sensitive_names(raw, leak):
    out = redact(raw)
    assert leak not in out and SECRET_MARK in out, out


@pytest.mark.parametrize("raw", ["the password: please reset it", "note: key lime pie", "time: 10:30", "tokens are cheap", "keyboard: Logitech"])
def test_prose_with_a_colon_is_not_taken_for_a_secret_unless_the_name_is_sensitive(raw):
    # "password: please" does look like NAME: value; the rule is deliberately strict for sensitive names only
    out = redact(raw)
    if raw.startswith("the password"):
        assert SECRET_MARK in out
    else:
        assert out == raw


@pytest.mark.parametrize("raw,leak", [
    ("postgres://user:pa@ss@host/db", "ss@"), ("postgres://user:p@ssw0rd@db.internal:5432/x", "ssw0rd"), ("https://u:p@a.com/x", "u:p"),
    ("redis://:secret@host", None),
])
def test_url_credentials_are_hidden_up_to_the_last_at(raw, leak):
    out = redact(raw)
    assert SECRET_MARK in out or leak is None
    if leak:
        assert leak not in out
    assert out.startswith(("postgres://•••@host", "postgres://•••@db.internal", "https://•••@a.com")) or leak is None


# ── B6 review: no input makes it slow ────────────────────────────────────────────────────────────────────────────────────────────
N = 200_000
ADVERSARIAL = {
    "a.": "a." * (N // 2), "a-": "a-" * (N // 2), "key=": "KEY=" * (N // 4), "=:": "=" * N, ":": ":" * N, "key:": "key:" * (N // 4),
    "scheme": "a://" + "b:" * (N // 2), "url_dots": "a." * (N // 2) + "://", "creds": "postgres://user:pa@ss@host " * (N // 28),
    "ats": "x://a:" + "@" * N, "long_url": "https://" + "a" * N + ":" + "b" * N + "@", "bearer": "Bearer " * (N // 7),
    "roots": " /data" * (N // 6), "tilde": " ~/" * (N // 3), "quotes": ('"' + "a" * 50) * (N // 51), "jsonkey": '"KEY' * (N // 4),
    "pk": "-----BEGIN " * (N // 11), "b64": "A" * N, "jwt": "eyJaaaaa." * (N // 9), "sk": "sk-" * (N // 3), "ws": " " * N,
    "arabic": "كلمة السر " * (N // 10), "auth": "authorization: Token " * (N // 21), "spaces_eq": "key" + " " * N + "=",
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_adversarial_input_is_fast(name):
    start = time.perf_counter()
    safe_snippet(ADVERSARIAL[name])
    assert time.perf_counter() - start < 0.05, name


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_the_patterns_are_linear_even_without_the_length_cap(name, monkeypatch):
    """The cap is the first defence; this proves the second: with the cap lifted to the whole 200 KB no pattern is quadratic."""
    monkeypatch.setattr(snippet_redact, "MAX_REDACT_CHARS", 10**9)
    start = time.perf_counter()
    redact(ADVERSARIAL[name])
    assert time.perf_counter() - start < 1.0, name


def test_only_the_first_4096_characters_are_looked_at():
    out = redact("ab " * 1700 + "sk-ant-api03-abcdefghijklmnop1234")
    assert len(out) == 4096 and "sk-ant" not in out  # the tail beyond the cap is not returned at all
    assert safe_snippet("x " * 3000 + "sk-ant-api03-abcdefghijklmnop1234") is not None
