"""B8-3: the realtime voice call's signed door to the engine (app/basht_voice_call.py), behind BASHT_VOICE_CALL.

The engine is faked at the one network seam (app.basht_chat.urlopen). Covered: off = nothing changes; the capability; signing; payload caps;
rate limits; honest error mapping; and above all that the ephemeral client secret is in the start answer and NOWHERE else."""
import hashlib
import hmac
import io
import json
import logging
from urllib.error import HTTPError, URLError

import pytest

from app import basht_chat as bc
from app import basht_voice_call as vc
from app.audit import audit_log
from tests.test_basht_voice_status import URL, call, client, env  # noqa: F401  (shared fixtures: signed calls)

SIGNING = "bridge-signing-secret-0123456789abcdef-0123456789"
SECRET = "ek_SECRET_0123456789abcdefghijklmnop"   # the ephemeral client secret (a test value)
SID = "call_0123456789abcdef"
OFFER = "https://api.openai.com/v1/realtime/calls"
# what the engine answers to /voice/call/start (src/app-bridge-voice-call.js) and the fixed view the app passes on
START_OK = {"ok": True, "sessionId": SID, "clientSecret": SECRET, "expiresAt": 1_780_000_000_000, "provider": "openai", "transport": "webrtc", "offerUrl": OFFER,
            "model": "gpt-realtime-2.1", "voice": "cedar", "language": "ar", "brain": "agent-consult", "tool": "openclaw_agent_consult", "maxDurationSec": 600,
            "endsAt": 1_780_000_600_000, "budget": {"dailyMaxSec": 1800, "usedSec": 600, "remainingSec": 1200, "resetsAt": 1_780_100_000_000}}
VIEW = {"sessionId": SID, "clientSecret": SECRET, "offerUrl": OFFER, "expiresAt": 1_780_000_000_000, "model": "gpt-realtime-2.1", "voice": "cedar", "maxDurationSec": 600}
TOOL_OK = {"ok": True, "sessionId": SID, "toolCallId": "call_abc-1", "status": "final", "text": "الجواب", "truncated": False, "durationMs": 1200}
STATUS_ON = {"ok": True, "features": ["voice.speak.v2", "voice.call.v1"], "voice": {"speak": "ready"}}
P = "/internal/v1/basht/voice-call"


class _Res(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.headers = {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture(autouse=True)
def _reset(monkeypatch, env):
    vc.reset_limits()
    monkeypatch.setenv("BASHT_BRIDGE_SIGNING_SECRET", SIGNING)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("BASHT_VOICE_CALL", "on")


@pytest.fixture
def eng(monkeypatch):
    """The faked engine: records every request (path, method, headers, body) and answers from `replies` (a value or an exception)."""
    class E:
        calls: list[dict] = []
        replies: dict = {"/status": STATUS_ON, vc.PATH_START: START_OK, vc.PATH_TOOL: TOOL_OK, vc.PATH_END: {"ok": True}}

    E.calls, E.replies = [], dict(E.replies)

    def fake(req, timeout):
        path = req.full_url.removeprefix(URL + "/app/v1")
        E.calls.append({"path": path, "method": req.get_method(), "timeout": timeout, "headers": {k.lower(): v for k, v in req.header_items()},
                        "body": req.data, "target": req.selector})
        r = E.replies[path]
        if isinstance(r, Exception):
            raise r
        return _Res(json.dumps(r).encode())

    monkeypatch.setattr(bc, "urlopen", fake)
    return E


def _err(code, **body):
    return HTTPError(URL, code, "x", {}, io.BytesIO(json.dumps({"ok": False, **body}).encode()))


def post(client, route, body):
    return call(client, "POST", f"{P}/{route}", body)


def engine_calls(eng, path):
    return [c for c in eng.calls if c["path"] == path]


# ── OFF: nothing changes ─────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("route,body", [("start", {}), ("tool", {"sessionId": SID, "callId": "c1", "name": vc.TOOL_NAME, "args": {}}), ("end", {"sessionId": SID})])
def test_flag_off_every_route_is_404_and_the_engine_is_never_called(client, eng, route, body):
    r = post(client, route, body)
    assert r.status_code == 404 and r.json()["detail"] == {"code": "voice_call_unavailable"}
    assert eng.calls == []


@pytest.mark.parametrize("route,body", [("start", {"language": "arabic; drop"}), ("tool", {"sessionId": "bad id", "name": 1}), ("tool", {}), ("end", {"sessionId": ""}), ("end", {})])
def test_flag_off_an_invalid_body_is_404_not_422(client, eng, route, body):
    r = post(client, route, body)
    assert r.status_code == 404 and r.json()["detail"] == {"code": "voice_call_unavailable"} and eng.calls == []


@pytest.mark.parametrize("value", ["", "1", "true", "ON", "yes", "off"])
def test_only_the_exact_value_on_turns_the_flag_on(client, eng, monkeypatch, value):
    monkeypatch.setenv("BASHT_VOICE_CALL", value)
    assert post(client, "start", {}).status_code == 404


def test_unsigned_calls_are_401_with_the_flag_on_or_off(client, eng, monkeypatch):
    assert client.post(f"{P}/start", json={}).status_code == 401
    monkeypatch.setenv("BASHT_VOICE_CALL", "on")
    assert client.post(f"{P}/start", json={}).status_code == 401 and client.post(f"{P}/tool", json={}).status_code == 401
    assert eng.calls == []


def test_engine_status_is_byte_identical_with_the_flag_off_whatever_the_engine_advertises(client, eng, monkeypatch):
    plain = {"ok": True, "features": ["voice.speak.v2", "signing.v1"], "link": {"state": "up"}, "voice": {"speak": "ready"}}
    eng.replies["/status"] = plain
    base = call(client, "GET", "/internal/v1/basht/engine-status").json()
    bc.reset_limits()
    eng.replies["/status"] = {**plain, "features": plain["features"] + ["voice.call.v1"], "voiceCall": {"enabled": True}}
    off = call(client, "GET", "/internal/v1/basht/engine-status").json()
    assert off == base and "capabilities" not in off and "voice.call.v1" not in off["features"] and "voiceCall" not in off


# ── the capability ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_capability_true_only_with_flag_and_engine_feature(client, eng, on):
    j = call(client, "GET", "/internal/v1/basht/engine-status").json()
    assert j["capabilities"] == {"voice_call": True} and "voice.call.v1" in j["features"]
    bc.reset_limits()
    eng.replies["/status"] = {"ok": True, "features": ["voice.speak.v2"], "voice": {"speak": "ready"}}  # the engine's own flag is off
    j = call(client, "GET", "/internal/v1/basht/engine-status").json()
    assert j["capabilities"] == {"voice_call": False} and "voice.call.v1" not in j["features"]


def test_capability_is_independent_of_the_threads_flag_and_adds_to_it(client, eng, on, monkeypatch):
    j = call(client, "GET", "/internal/v1/basht/engine-status").json()
    assert set(j["capabilities"]) == {"voice_call"}  # BASHT_THREADS is off: no B6/B7 capability keys appear
    bc.reset_limits()
    monkeypatch.setenv("BASHT_THREADS", "on")
    j = call(client, "GET", "/internal/v1/basht/engine-status").json()
    assert j["capabilities"]["voice_call"] is True and "search_v2" in j["capabilities"]


# ── start ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_start_returns_the_fixed_shape_once_and_signs_the_engine_call(client, eng, on):
    r = post(client, "start", {})
    assert r.status_code == 200
    assert r.json() == VIEW
    assert r.headers["cache-control"] == "no-store"
    (c,) = engine_calls(eng, vc.PATH_START)
    assert c["method"] == "POST" and c["body"] == b"{}" and c["headers"]["authorization"] == "Bearer app-token-0123456789abcdef0123456789abcd"
    # the bridge signature (basht-bridge-v1) over the exact body and target
    sha = hashlib.sha256(c["body"]).hexdigest()
    canon = "\n".join(["basht-bridge-v1", "POST", c["target"], c["headers"]["x-basht-timestamp"], c["headers"]["x-basht-nonce"], sha]).encode()
    assert c["headers"]["x-basht-content-sha256"] == sha
    assert c["headers"]["x-basht-signature"] == "v1=" + hmac.new(SIGNING.encode(), canon, hashlib.sha256).hexdigest()
    assert SIGNING not in json.dumps(r.json())


def test_start_never_forwards_a_field_the_engine_refuses_any_field_in_start(client, eng, on):
    assert post(client, "start", {"language": "ar"}).status_code == 200
    assert json.loads(engine_calls(eng, vc.PATH_START)[0]["body"]) == {}  # the engine answers 400 unexpected_field to anything else
    assert post(client, "start", {"language": "arabic; drop table"}).status_code == 422


def test_the_secret_is_never_logged_audited_or_echoed(client, eng, on, caplog):
    caplog.set_level(logging.DEBUG)
    r = post(client, "start", {})
    assert r.json()["clientSecret"] == SECRET
    assert SECRET not in json.dumps(audit_log.recent(50)) and SECRET not in caplog.text
    # not even its length, and nothing of the session id
    ev = audit_log.recent(1)[0]
    assert ev["event"] == "basht.voice_call_start" and ev["status"] == "ok" and set(ev) <= {"id", "ts", "event", "status", "ms", "max_s"}
    # a malformed start answer is refused whole: neither the secret nor the garbage comes back
    for bad in ({**START_OK, "clientSecret": "has space in it 012345"}, {**START_OK, "clientSecret": "short"}, {**START_OK, "sessionId": "../etc"},
                {**START_OK, "model": "gpt realtime"}, {**START_OK, "maxDurationSec": 0}, {**START_OK, "maxDurationSec": True}, {**START_OK, "voice": ""},
                {k: v for k, v in START_OK.items() if k != "clientSecret"}, {**START_OK, "ok": False}, {**START_OK, "offerUrl": None},
                {k: v for k, v in START_OK.items() if k != "offerUrl"}, ["x"]):
        vc.reset_limits()
        eng.replies[vc.PATH_START] = bad
        r = post(client, "start", {})
        assert r.status_code == 502 and r.json()["detail"] == {"code": "basht_unavailable"} and "ek_" not in r.text
    assert SECRET not in json.dumps(audit_log.recent(50)) and SECRET not in caplog.text


def test_extra_engine_fields_never_pass_through(client, eng, on):
    eng.replies[vc.PATH_START] = {**START_OK, "providerKey": "sk-LEAK", "internalUrl": "http://10.0.0.5", "debug": {"x": 1}}
    r = post(client, "start", {})
    assert r.status_code == 200 and r.json() == VIEW and "sk-LEAK" not in r.text and "10.0.0.5" not in r.text and "budget" not in r.text


@pytest.mark.parametrize("url", ["http://api.openai.com/v1/realtime/calls", "https://evil.example/v1/realtime/calls", "https://api.openai.com.evil.example/x",
                                 "https://user:pw@api.openai.com/x", "https://api.openai.com:8443/x", "https://api.openai.com/x#frag", "//api.openai.com/x",
                                 "https://api.openai.com/ x", "wss://api.openai.com/x", "https://API.OPENAI.COM.evil/x", 7, "", "h" * 400])
def test_a_foreign_offer_url_refuses_the_whole_call_so_the_secret_never_leaves(client, eng, on, url):
    eng.replies[vc.PATH_START] = {**START_OK, "offerUrl": url}
    r = post(client, "start", {})
    assert r.status_code == 502 and "ek_" not in r.text and r.json()["detail"] == {"code": "basht_unavailable"}


def test_offer_headers_are_an_allowlist(client, eng, on):
    eng.replies[vc.PATH_START] = {**START_OK, "offerHeaders": {"OpenAI-Beta": "realtime=v1", "Authorization": "Bearer sk-LEAK", "OpenAI-Organization": "org-x", "x": 1}}
    r = post(client, "start", {})
    assert r.json() == {**VIEW, "offerHeaders": {"OpenAI-Beta": "realtime=v1"}} and "sk-LEAK" not in r.text and "org-x" not in r.text
    eng.replies[vc.PATH_START] = {**START_OK, "offerHeaders": {"openai-beta": "a\nb"}}
    assert "offerHeaders" not in post(client, "start", {}).json()


def test_start_needs_the_engine_to_advertise_the_call_before_any_start_request(client, eng, on):
    eng.replies["/status"] = {"ok": True, "features": ["voice.speak.v2"]}
    r = post(client, "start", {})
    assert r.status_code == 400 and r.json()["detail"] == {"code": "voice_call_unavailable", "reason": "disabled"}
    assert engine_calls(eng, vc.PATH_START) == []
    assert audit_log.recent(1)[0]["status"] == "voice_call_unavailable"


def test_start_with_an_unreadable_engine_status_is_unavailable(client, eng, on):
    eng.replies["/status"] = URLError("down")
    r = post(client, "start", {})
    assert r.status_code == 502 and r.json()["detail"] == {"code": "basht_unavailable"} and engine_calls(eng, vc.PATH_START) == []


@pytest.mark.parametrize("reply,status,detail", [
    (_err(404, error="voice_call_unavailable", reason="no_voice_link"), 400, {"code": "voice_call_unavailable", "reason": "unconfigured"}),
    (_err(404, error="voice_call_unavailable", reason="signing_required"), 400, {"code": "voice_call_unavailable", "reason": "unconfigured"}),
    (HTTPError(URL, 404, "x", {}, io.BytesIO(b"<html>")), 400, {"code": "voice_call_unavailable", "reason": "unconfigured"}),
    (_err(404, error="not_found"), 400, {"code": "voice_call_unavailable", "reason": "unconfigured"}),
    (_err(409, error="busy"), 409, {"code": "busy", "reason": "busy"}),
    (_err(429, error="rate_limited"), 429, {"code": "rate_limited", "reason": "per_minute"}),
    (_err(429, error="daily_budget_exhausted", resetsAt=1_780_100_000_000), 409, {"code": "limit_reached", "reason": "daily_limit"}),
    (_err(503, error="voice_unavailable", reason="link_down"), 502, {"code": "basht_unavailable", "reason": "link_down"}),
    (_err(503, error="voice_unavailable", reason="scopes_too_broad"), 502, {"code": "basht_unavailable", "reason": "unconfigured"}),
    (_err(502, error="voice_unavailable", reason="provider_error"), 502, {"code": "basht_unavailable", "reason": "provider_error"}),
    (_err(502, error="voice_unavailable", reason="provider_mismatch"), 502, {"code": "basht_unavailable", "reason": "provider_error"}),
    (_err(503, error="voice_unavailable", reason="timeout"), 502, {"code": "basht_unavailable", "reason": "timeout"}),
    (_err(400, error="bad_request", reason="unexpected_field"), 400, {"code": "bad_request", "reason": "bad_request"}),
    (_err(500, error="engine_error"), 502, {"code": "basht_unavailable", "reason": "engine_error"}),
    (_err(500, error="boom", message="provider key sk-secret rejected"), 502, {"code": "basht_unavailable", "reason": "engine_error"}),
    (HTTPError(URL, 401, "x", {}, io.BytesIO(json.dumps({"ok": False, "error": "signature_required"}).encode())), 502, {"code": "basht_unavailable"}),
    (URLError("down"), 502, {"code": "basht_unavailable"}),
    (TimeoutError(), 502, {"code": "basht_unavailable"}),
])
def test_start_refusals_are_mapped_to_honest_fixed_answers(client, eng, on, reply, status, detail):
    eng.replies[vc.PATH_START] = reply
    r = post(client, "start", {})
    assert r.status_code == status and r.json()["detail"] == detail and "sk-secret" not in r.text


@pytest.mark.parametrize("reason", ["/etc/passwd", "provider said sk-abc", "", None, 7, ["busy"], "BUSY", "busy "])
def test_reasons_outside_the_allowlist_are_dropped(client, eng, on, reason):
    eng.replies[vc.PATH_START] = _err(404, error="voice_call_unavailable", reason=reason)
    r = post(client, "start", {})
    assert r.json()["detail"] == {"code": "voice_call_unavailable", "reason": "unconfigured"}  # the fixed default, never the engine's text


def test_an_oversized_engine_answer_is_refused(client, eng, on):
    eng.replies[vc.PATH_START] = {**START_OK, "pad": "x" * (vc.MAX_RESPONSE_BYTES + 10)}
    r = post(client, "start", {})
    assert r.status_code == 502 and "ek_" not in r.text


def test_start_rate_limits_per_minute_and_per_hour(client, eng, on, monkeypatch):
    for _ in range(vc.START_PER_MINUTE):
        assert post(client, "start", {}).status_code == 200
    r = post(client, "start", {})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
    assert len(engine_calls(eng, vc.PATH_START)) == vc.START_PER_MINUTE  # the refused one never reached the engine
    assert audit_log.recent(1)[0]["status"] == "rate_limited"
    vc.reset_limits()
    monkeypatch.setattr(vc, "START_PER_HOUR", 2)
    assert [post(client, "start", {}).status_code for _ in range(3)] == [200, 200, 429]


def test_unconfigured_engine_is_503_not_an_attempt(client, eng, on, monkeypatch):
    monkeypatch.delenv("BASHT_CORE_URL")
    r = post(client, "start", {})
    assert r.status_code == 503 and r.json()["detail"] == {"code": "basht_unconfigured"} and eng.calls == []


# ── tool ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
TOOL = {"sessionId": SID, "callId": "call_abc-1", "name": vc.TOOL_NAME, "args": {"question": "كم عدد فواتير اليوم؟"}}


def test_tool_forwards_the_consult_and_returns_the_text(client, eng, on):
    eng.replies[vc.PATH_TOOL] = {**TOOL_OK, "text": "٣ فواتير", "extra": "x"}
    r = post(client, "tool", TOOL)
    assert r.status_code == 200 and r.json() == {"result": "٣ فواتير"}
    (c,) = engine_calls(eng, vc.PATH_TOOL)
    # the engine's names: the page's `callId` is the engine's `toolCallId`
    assert json.loads(c["body"]) == {"sessionId": SID, "toolCallId": "call_abc-1", "name": vc.TOOL_NAME, "args": TOOL["args"]} and c["timeout"] == vc.TOOL_TIMEOUT and c["headers"]["x-basht-signature"].startswith("v1=")
    ev = audit_log.recent(1)[0]
    assert ev["event"] == "basht.voice_call_tool" and ev["status"] == "ok" and ev["chars"] == len("٣ فواتير") and "bytes" in ev and "ms" in ev
    blob = json.dumps(audit_log.recent(50), ensure_ascii=False)  # lengths and durations only: no question, no answer, no ids
    assert "فواتير" not in blob and SID not in blob and "call_abc" not in blob


@pytest.mark.parametrize("name", ["exec", "openclaw_agent_control", "", "OPENCLAW_AGENT_CONSULT", "openclaw_agent_consult "])
def test_only_the_consult_tool_is_ever_forwarded(client, eng, on, name):
    r = post(client, "tool", {**TOOL, "name": name})
    assert r.status_code == 400 and engine_calls(eng, vc.PATH_TOOL) == []


@pytest.mark.parametrize("bad", [{"sessionId": ""}, {"sessionId": "../x"}, {"sessionId": "a" * 129}, {"sessionId": "a.b"}, {"callId": "a" * 129}, {"callId": ""}, {"callId": "a b"}, {"args": "text"}, {"args": [1]}])
def test_tool_ids_and_args_are_validated(client, eng, on, bad):
    assert post(client, "tool", {**TOOL, **bad}).status_code == 422 and engine_calls(eng, vc.PATH_TOOL) == []


def test_oversized_args_are_refused_before_the_engine(client, eng, on):
    r = post(client, "tool", {**TOOL, "args": {"question": "ا" * vc.MAX_ARGS_BYTES}})
    assert r.status_code == 413 and engine_calls(eng, vc.PATH_TOOL) == []


def test_a_huge_result_is_cut_and_a_non_text_result_is_refused(client, eng, on):
    eng.replies[vc.PATH_TOOL] = {**TOOL_OK, "text": "x" * (vc.MAX_RESULT_CHARS + 500)}
    assert len(post(client, "tool", TOOL).json()["result"]) == vc.MAX_RESULT_CHARS
    for bad in ({**TOOL_OK, "text": {"a": 1}}, {**TOOL_OK, "text": None}, {"ok": True}, {"result": "x"}, {**TOOL_OK, "ok": False}):
        eng.replies[vc.PATH_TOOL] = bad
        r = post(client, "tool", TOOL)
        assert r.status_code == 502 and r.json()["detail"] == {"code": "basht_unavailable"}


def test_tool_errors_are_mapped_and_a_gone_session_is_session_ended(client, eng, on):
    for reply, status, detail in [
        (_err(404, error="unknown_session"), 409, {"code": "session_ended", "reason": "session_unknown"}),
        (_err(410, error="session_ended"), 409, {"code": "session_ended", "reason": "session_expired"}),
        (_err(403, error="tool_not_allowed"), 400, {"code": "bad_request", "reason": "bad_request"}),
        (_err(409, error="tool_call_conflict"), 400, {"code": "bad_request", "reason": "bad_request"}),
        (_err(400, error="bad_args", reason="question_required"), 400, {"code": "bad_request", "reason": "bad_request"}),
        (_err(413, error="args_too_large", maxChars=4000), 413, {"code": "too_large"}),
        (_err(429, error="tool_busy"), 429, {"code": "rate_limited", "reason": "per_minute"}),
        (_err(429, error="too_many_tool_calls"), 409, {"code": "limit_reached", "reason": "budget"}),
        (_err(504, error="tool_timeout"), 502, {"code": "basht_unavailable", "reason": "timeout"}),
        (_err(502, error="tool_failed", reason="refused"), 502, {"code": "basht_unavailable", "reason": "tool_failed"}),
        (_err(502, error="tool_failed", reason="aborted"), 502, {"code": "basht_unavailable", "reason": "tool_failed"}),
        (_err(500, error="engine_error"), 502, {"code": "basht_unavailable", "reason": "engine_error"}),
        (URLError("down"), 502, {"code": "basht_unavailable"}),
    ]:
        vc.reset_limits()
        eng.replies[vc.PATH_TOOL] = reply
        r = post(client, "tool", TOOL)
        assert (r.status_code, r.json()["detail"]) == (status, detail), reply


def test_tool_rate_limit(client, eng, on):
    for _ in range(vc.TOOL_PER_MINUTE):
        assert post(client, "tool", TOOL).status_code == 200
    assert post(client, "tool", TOOL).status_code == 429 and len(engine_calls(eng, vc.PATH_TOOL)) == vc.TOOL_PER_MINUTE


# ── end ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_end_frees_the_call_and_audits_a_duration_only(client, eng, on):
    post(client, "start", {})
    r = post(client, "end", {"sessionId": SID})
    assert r.status_code == 200 and r.json() == {"ok": True}
    (c,) = engine_calls(eng, vc.PATH_END)
    assert json.loads(c["body"]) == {"sessionId": SID}
    ev = audit_log.recent(1)[0]
    assert ev["event"] == "basht.voice_call_end" and ev["status"] == "ok" and isinstance(ev["call_ms"], int)
    assert SID not in json.dumps(audit_log.recent(50)) and SECRET not in json.dumps(audit_log.recent(50))


def test_ending_an_already_ended_call_is_ok(client, eng, on):
    eng.replies[vc.PATH_END] = {"ok": True, "sessionId": SID, "ended": False, "alreadyEnded": True, "durationSec": 12}
    assert post(client, "end", {"sessionId": SID}).json() == {"ok": True}
    eng.replies[vc.PATH_END] = _err(404, error="unknown_session")
    assert post(client, "end", {"sessionId": SID}).json() == {"ok": True}
    eng.replies[vc.PATH_END] = _err(500, error="engine_error")
    assert post(client, "end", {"sessionId": SID}).status_code == 502


def test_end_validates_and_limits(client, eng, on):
    assert post(client, "end", {"sessionId": "bad id"}).status_code == 422 and engine_calls(eng, vc.PATH_END) == []
    for _ in range(vc.END_PER_MINUTE):
        assert post(client, "end", {"sessionId": SID}).status_code == 200
    assert post(client, "end", {"sessionId": SID}).status_code == 429


def test_the_call_state_is_bounded(client, eng, on):
    for i in range(80):
        vc.reset_limits() if i % 4 == 0 else None
        eng.replies[vc.PATH_START] = {**START_OK, "sessionId": f"call_{i:04d}"}
        post(client, "start", {})
    assert len(vc._calls) <= 51  # noqa: SLF001


# ── review fixes: timeouts, orphans, endsAt, ids, event loop ─────────────────────────────────────────────────────────────────────
def test_start_outlasts_the_engines_own_worst_case():
    assert vc.START_TIMEOUT >= 45.0  # engine: 10 s connect + 30 s create (the BFF waits longer still)


def test_start_timeout_reaches_the_engine_call(client, eng, on):
    post(client, "start", {})
    assert engine_calls(eng, vc.PATH_START)[0]["timeout"] == vc.START_TIMEOUT


@pytest.mark.parametrize("bad", [{"sessionId": "a" * 129}, {"model": "gpt realtime"}, {"voice": ""}, {"maxDurationSec": 5}, {"maxDurationSec": 4000},
                                 {"clientSecret": "has space 0123456789"}, {"offerUrl": "https://evil.example/x"}])
def test_a_refused_start_answer_hangs_the_engines_call_up_when_its_id_can_be_read(client, eng, on, bad):
    eng.replies[vc.PATH_START] = {**START_OK, **bad}
    r = post(client, "start", {})
    assert r.status_code == 502 and "ek_" not in r.text
    ends = engine_calls(eng, vc.PATH_END)
    if len(bad.get("sessionId", "")) > 128:
        assert ends == []  # not an id the engine could hold either
    else:
        assert [json.loads(c["body"]) for c in ends] == [{"sessionId": SID}]
    assert SID not in json.dumps(audit_log.recent(50))


def test_a_failing_cleanup_end_does_not_change_the_answer(client, eng, on):
    eng.replies[vc.PATH_START] = {**START_OK, "model": "a b"}
    eng.replies[vc.PATH_END] = URLError("down")
    r = post(client, "start", {})
    assert r.status_code == 502 and r.json()["detail"] == {"code": "basht_unavailable"}


def test_ids_follow_the_engines_shapes(client, eng, on):
    ok = {**TOOL, "sessionId": "s" * 128, "callId": "call_a.b:c-1" + "x" * 100}
    assert post(client, "tool", ok).status_code == 200
    assert json.loads(engine_calls(eng, vc.PATH_TOOL)[0]["body"])["toolCallId"] == ok["callId"]
    assert post(client, "end", {"sessionId": "s" * 128}).status_code == 200
    assert post(client, "end", {"sessionId": "a.b"}).status_code == 422  # a session id has no '.' or ':'


def test_ends_at_is_forwarded_only_inside_the_call_window(client, eng, on):
    import time as _t
    now = _t.time() * 1000
    good = int(now + 590_000)
    eng.replies[vc.PATH_START] = {**START_OK, "endsAt": good}
    assert post(client, "start", {}).json()["endsAt"] == good
    for bad in (now - 120_000, now + 600_000 + 120_000, "soon", None, True, 0, -5, float("inf") if False else 1e18):
        vc.reset_limits()
        eng.replies[vc.PATH_START] = {**START_OK, "endsAt": bad}
        r = post(client, "start", {})
        assert r.status_code == 200 and "endsAt" not in r.json(), bad
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp((now + 300_000) / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
    vc.reset_limits()
    eng.replies[vc.PATH_START] = {**START_OK, "endsAt": iso}
    assert abs(post(client, "start", {}).json()["endsAt"] - (now + 300_000)) < 5_000
    vc.reset_limits()
    eng.replies[vc.PATH_START] = {k: v for k, v in START_OK.items() if k != "endsAt"}
    assert "endsAt" not in post(client, "start", {}).json()


def test_the_engine_status_lookup_never_runs_on_the_event_loop(client, eng, on, monkeypatch):
    import asyncio
    seen = {}
    real = bc._engine_status_raw

    def spy():
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return real()

    monkeypatch.setattr(bc, "_engine_status_raw", spy)
    assert post(client, "start", {}).status_code == 200
    assert seen == {"on_loop": False}


@pytest.mark.parametrize("status,error,reason,want_status,want_code,want_reason", [
    (404, "voice_call_unavailable", "resume_guard_missing", 400, "voice_call_unavailable", "guards_missing"),
    (404, "voice_call_unavailable", "taint_unavailable", 400, "voice_call_unavailable", "guards_missing"),
    (404, "voice_call_unavailable", "owner_allow_from", 400, "voice_call_unavailable", "guards_missing"),
    (404, "voice_call_unavailable", "config_unreadable", 400, "voice_call_unavailable", "guards_missing"),
    (503, "voice_unavailable", "taint_failed", 502, "basht_unavailable", "guard_failed"),
    (404, "voice_call_unavailable", "no_voice_token", 400, "voice_call_unavailable", "token_missing"),
    (503, "voice_unavailable", "no_voice_token", 502, "basht_unavailable", "token_missing"),
    (429, "daily_budget_exhausted", "daily_budget_exhausted", 409, "limit_reached", "daily_limit"),
])
def test_the_engines_activation_guard_reasons_map_to_fixed_user_facing_ones(client, eng, on, status, error, reason, want_status, want_code, want_reason):
    eng.replies[vc.PATH_START] = _err(status, error=error, reason=reason, message="engine free text sk-LEAK")
    r = post(client, "start", {})
    assert r.status_code == want_status and r.json()["detail"] == {"code": want_code, "reason": want_reason} and "sk-LEAK" not in r.text
    assert want_reason in vc.VOICE_CALL_REASONS
