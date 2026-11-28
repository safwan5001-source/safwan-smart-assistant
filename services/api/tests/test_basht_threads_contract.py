"""B4: the API <-> engine thread contract, checked against the ENGINE's own record of it.

tests/fixtures/basht-threads-contract.json is generated from the engine code (openclaw-railway-template 7fc95c5; generator:
tests/fixtures/gen_basht_threads_contract.mjs): its constants are imported from the engine's modules and every `case` is the REAL
bridge router's answer to a scenario. Regenerate it against a new engine commit and these tests say what drifted. No database."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app import basht_chat as bc
from app import basht_threads as bt

FIX = json.loads((Path(__file__).parent / "fixtures" / "basht-threads-contract.json").read_text())
C, CASES = FIX["constants"], FIX["cases"]
K1 = "11111111-1111-4111-8111-111111111111"
A = "a" * 32


def test_the_fixture_names_its_source():
    assert FIX["source"]["repo"] == "openclaw-railway-template" and FIX["source"]["commit"] == "7fc95c5"
    assert set(FIX["source"]["files"]) >= {"src/thread-keys.js", "src/app-bridge-threads.js", "docs/BASHT_APP_BRIDGE.md"}


def test_constants_match_the_engine():
    assert C["flag"] == {"name": "BASHT_THREADS", "on": "on"}
    assert tuple(C["threadFeatures"]) == bt.THREAD_FEATURES == bc.THREAD_FEATURES
    assert set(bt.REQUIRED_FEATURES) <= set(C["threadFeatures"])
    assert list(bt.DEFINITE_REFUSALS) == C["definiteRefusals"]  # the closed list, same order
    assert C["alreadySent"] == bt.ALREADY_SENT and bt.ALREADY_SENT not in bt.DEFINITE_REFUSALS
    assert tuple(C["neverResend"]) == bt.NEVER_RESEND
    assert C["resendWindowMs"] == bt.RESEND_WINDOW.total_seconds() * 1000
    assert C["legacyTid"] == bt.LEGACY_TID
    assert C["tidPattern"] == "^" + bt.TID_RE.pattern + "$" and C["clientMsgIdPattern"] == "^" + bt.CLIENT_MSG_ID_RE.pattern + "$"
    assert tuple(C["runStatuses"]) == bt.RUN_STATUSES
    assert C["historyMaxLimit"] == bt.HistoryBody.model_fields["limit"].metadata[1].le
    assert set(C["stopClass"].values()) == {"done", "error", "stopped"}  # the API maps exactly these run statuses to send states
    assert {"done", "error", "stopped"} == set(bt._TERMINAL)


def test_every_definite_refusal_has_its_status_in_the_recorded_answers():
    seen = {}
    for c in CASES.values():
        e = c["body"].get("error") if isinstance(c["body"], dict) else None
        if e in bt.DEFINITE_REFUSALS and c["request"]["path"].endswith("/send"):
            seen.setdefault(e, set()).add(c["status"])
    assert set(seen) == set(bt.DEFINITE_REFUSALS), "a definite refusal without a recorded engine answer"
    for code, statuses in seen.items():
        assert statuses == {bt.DEFINITE_REFUSALS[code]}, code


def _expected(c) -> str:
    if c["status"] == 202:
        return "accepted"
    e = c["body"].get("error")
    return "rejected" if e in C["definiteRefusals"] else "unknown"


SENDS = sorted(k for k, c in CASES.items() if c["request"]["path"].endswith("/send") and k.startswith("send."))


@pytest.mark.parametrize("name", SENDS)
def test_classification_of_every_recorded_send_answer(name):
    c = CASES[name]
    tid = c["request"]["path"].split("/")[2]
    k = c["request"]["body"]["clientMsgId"]
    o = bt.classify_send(bt.Answer(c["status"], c["body"]), k, tid)
    assert o.state == _expected(c), name
    if o.state == "rejected":
        assert o.refusal == c["body"]["error"]
    if o.state == "accepted":
        assert o.boot == c["body"]["boot"] and (o.session_sha256 or b"").hex() == (c["body"]["sessionSha256"] or "")


def test_already_sent_and_outcome_unknown_are_never_definite():
    for name in ("send.already_sent", "send.already_sent_engine", "send.outcome_unknown_ack_lost", "send.outcome_unknown_exception"):
        c = CASES[name]
        assert bt.classify_send(bt.Answer(c["status"], c["body"]), K1, A).state == "unknown", name
    assert bt.classify_send(bt.Answer(None, None), K1, A).state == "unknown"  # no HTTP answer at all


def test_a_202_for_another_id_or_thread_is_not_an_accept():
    c = CASES["send.accepted"]
    assert bt.classify_send(bt.Answer(202, c["body"]), "22222222-2222-4222-8222-222222222222", A).state == "unknown"
    assert bt.classify_send(bt.Answer(202, c["body"]), K1, "b" * 32).state == "unknown"
    assert bt.classify_send(bt.Answer(202, {**c["body"], "boot": "nothex"}), K1, A).state == "unknown"


def test_resend_answers_are_known_shapes():
    for name, c in CASES.items():
        if not name.startswith("resend."):
            continue
        if c["status"] == 202:
            assert c["body"]["resent"] is True and bt.classify_send(bt.Answer(202, c["body"]), K1, A).state == "accepted"
        elif c["body"]["error"] == "resend_not_allowed":
            assert c["body"]["reason"] in bt.RESEND_REASONS, name
        else:
            assert c["body"]["error"] in bt.DEFINITE_REFUSALS, name


# Every field the engine's run view has (docs "Run outcome"): a NEW field fails here until the API decides what it means.
RUN_KEYS = {"ok", "runId", "thread", "status", "text", "phase", "steps", "startedAt", "finishedAt", "interrupted", "resumed", "boot",
            "textPending", "located", "truncated", "incomplete", "errorCode"}


def test_run_views_have_only_known_fields_and_map_exactly():
    for name, c in CASES.items():
        if not name.startswith("runs.") or c["status"] != 200 or "status" not in c["body"]:
            continue
        b = c["body"]
        assert set(b) <= RUN_KEYS, (name, set(b) - RUN_KEYS)
        v = bt.run_view(b, K1)
        assert v["status"] == b["status"] and v["text"] == b["text"]
        assert (v["truncated"], v["incomplete"], v["text_pending"], v["located"], v["interrupted"]) == (
            b.get("truncated") is True, b.get("incomplete") is True, b.get("textPending") is True, b.get("located") is not False,
            b["interrupted"])
        if b.get("errorCode"):
            assert v["error_code"] == b["errorCode"]
        if b["resumed"]:
            assert v["resumed"]["run_id"] == b["resumed"]["runId"] and set(b["resumed"]) == {"runId", "text", "textPending"}


def test_read_shapes_are_known():
    assert set(CASES["sends.found"]["body"]) == {"ok", "thread", "runId", "found", "complete", "wait", "boot"}
    assert set(CASES["send.accepted"]["body"]) == {"ok", "runId", "thread", "ack", "boot", "sessionSha256"}
    assert CASES["send.accepted"]["body"]["ack"] in bt.ACKS and CASES["send.accepted_ack_ok"]["body"]["ack"] == "ok"
    for m in CASES["history.rows"]["body"]["messages"]:
        assert set(m) <= {"role", "text", "at", "id", "media", "runId", "provider", "model", "resumed", "fallback", "kind"}
    assert set(CASES["history.rows"]["body"]) == {"ok", "thread", "messages", "earlier", "found"}
    for v in CASES["state.mixed"]["body"]["threads"].values():
        assert set(v) <= {"exists", "archived", "archiveReason", "lastActivityAt", "hasActiveRun", "unknown"}
    for r in CASES["search.results"]["body"]["results"]:
        assert set(r) == {"tid", "messageId", "role", "at", "snippet"}
    assert set(CASES["model.started"]["body"]) == {"ok", "thread", "started", "model", "thinking", "fast", "archived"}
    rows = bc.history_rows(CASES["history.rows"]["body"]["messages"], thread=True)
    assert [r.get("resumed", False) for r in rows] == [False, False, True]


def test_capabilities_and_old_engine_shape():
    assert all(f in CASES["status.flag_on"]["body"]["features"] for f in bt.REQUIRED_FEATURES)
    assert not any(f in CASES["status.flag_off"]["body"]["features"] for f in bt.THREAD_FEATURES)
    assert CASES["status.flag_on"]["body"]["threads"]["definiteRefusals"] == C["definiteRefusals"]
    assert CASES["status.flag_on"]["body"]["writeLinkProfile"] == "A"  # D-B4-10 option A
    assert (CASES["route.flag_off"]["status"], CASES["route.flag_off"]["body"]) == (404, {"ok": False, "error": "not_found"})


def test_the_api_paths_it_calls_exist_in_the_engine_contract():
    """The engine paths the API builds are exactly the recorded ones (method + shape)."""
    recorded = {(c["request"]["method"], re.sub(r"[0-9a-f]{32}", "T", re.sub(r"[0-9a-f-]{36}", "K", c["request"]["path"].split("?")[0])))
                for c in CASES.values()}
    used = {("POST", "/threads/T/send"), ("GET", "/threads/T/sends/K"), ("POST", "/threads/T/sends/K/resend"),
            ("GET", "/threads/T/runs/K"), ("POST", "/threads/T/runs/K/abort"), ("GET", "/threads/T/history"), ("GET", "/threads/state"),
            ("POST", "/threads/T/restore"), ("POST", "/threads/legacy/reset"), ("POST", "/threads/search"), ("GET", "/threads/T/model"),
            ("POST", "/threads/T/model")}
    assert used <= recorded, used - recorded


def test_review_i1_a_refused_send_cannot_be_resent_with_its_id_but_a_new_id_goes_through():
    """Recorded from the real engine router (7fc95c5): after `busy` in a conversation with turns, the same-id resend with no session
    hash (the API never has one for a refused send) is session_changed: that is why the API resends a definite refusal as a NEW send.
    The successor through the ordinary send route is accepted. An unknown id the engine has no record of is closed the same way."""
    busy = CASES["review.busy_then_send"]
    assert bt.classify_send(bt.Answer(busy["status"], busy["body"]), busy["request"]["body"]["clientMsgId"], A).state == "rejected"
    r = CASES["review.resend_after_busy_null_hash"]
    assert (r["status"], r["body"]["error"], r["body"]["reason"]) == (409, "resend_not_allowed", "session_changed")
    assert r["body"]["reason"] in bt.FINAL_RESEND_REASONS
    n = CASES["review.successor_send"]
    assert bt.classify_send(bt.Answer(n["status"], n["body"]), n["request"]["body"]["clientMsgId"], A).state == "accepted"
    u = CASES["review.resend_unknown_no_record_null_hash"]
    assert u["body"]["reason"] in bt.FINAL_RESEND_REASONS


def test_every_bad_request_reason_the_api_trusts_is_one_the_engine_emits():
    """Review M-7: a 400 bad_request is definite only with a reason of the engine's send/resend validation."""
    import re as _re
    recorded = {c["body"].get("reason") for c in CASES.values() if isinstance(c["body"], dict) and c["body"].get("error") == "bad_request"}
    assert recorded <= set(bt.BAD_REQUEST_REASONS)
    assert bt.classify_send(bt.Answer(400, {"ok": False, "error": "bad_request"}), K1, A).state == "unknown"
    assert bt.classify_send(bt.Answer(400, {"ok": False, "error": "bad_request", "reason": "bad_message"}), K1, A).state == "rejected"
    assert all(_re.fullmatch(r"[a-z_]+", x) for x in bt.BAD_REQUEST_REASONS)
