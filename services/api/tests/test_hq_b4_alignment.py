"""P2 Track C, item 11 (coordination with P2-B4): HQ's shared session-key module matches what B4 ACTUALLY shipped.

Sources of truth checked here, not copied from docs:
  * the API side of B4 (app/basht_threads.py: LEGACY_TID, TID_RE, LEGACY_ID),
  * the engine contract fixture B4 generated from the engine code (tests/fixtures/basht-threads-contract.json: legacyTid,
    tidPattern, and the sha256 of the engine's src/thread-keys.js the key forms come from),
  * the engine key patterns of that exact file (QUALIFIED_THREAD_KEY_RE / UNQUALIFIED_THREAD_KEY_RE), mirrored below and pinned to
    the fixture's sha256: if B4 regenerates the fixture from a changed thread-keys.js, this test fails and the mirror is revisited.
No database is needed; the module is flag-independent.
"""
import json
import re
from pathlib import Path

import pytest

from app import basht_threads
from app.hq import session_keys

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "basht-threads-contract.json").read_text())
# engine src/thread-keys.js at the fixture's commit (sha256 below): the two key patterns, verbatim
ENGINE_THREAD_KEYS_SHA256 = "b9aea25e3def40e2f90ca53ed73d2b122a6ab3d2c9fe20f375e02eb43cc73ed1"
ENGINE_QUALIFIED = re.compile(r"^agent:main:app:owner(?::[0-9a-f]{32})?$")
ENGINE_UNQUALIFIED = re.compile(r"^app:owner(?::[0-9a-f]{32})?$")
TIDS = ["legacy", "0" * 32, "6f1c0e2a00004000800000000000000a", "f" * 32]


def test_the_mirrored_engine_patterns_are_from_the_file_b4_pinned():
    assert FIXTURE["source"]["files"]["src/thread-keys.js"] == ENGINE_THREAD_KEYS_SHA256


def test_tid_grammar_is_b4s():
    assert session_keys.LEGACY_TID == basht_threads.LEGACY_TID == FIXTURE["constants"]["legacyTid"]
    assert session_keys.TID_RE.pattern == basht_threads.TID_RE.pattern
    assert "^" + session_keys.TID_RE.pattern + "$" == FIXTURE["constants"]["tidPattern"]
    for bad in ("LEGACY", "Legacy", "0" * 31, "0" * 33, "A" * 32, "6f1c0e2a-0000-4000-8000-00000000000a", " " + "0" * 32, "owner"):
        with pytest.raises(ValueError):
            session_keys.parse_tid(bad)
        with pytest.raises(Exception):  # noqa: B017 - B4 refuses it too (400 bad_tid)
            basht_threads.parse_tid(bad)


@pytest.mark.parametrize("tid", TIDS)
def test_main_keys_are_exactly_the_engine_keys(tid):
    q, u = session_keys.build("main", tid), session_keys.unqualified(tid)
    assert ENGINE_QUALIFIED.fullmatch(q) and ENGINE_UNQUALIFIED.fullmatch(u)
    assert q == "agent:main:" + u                                   # engine: qualified = "agent:main:" + unqualified
    assert session_keys.thread_of_key(q) == tid                     # engine threadOfKey round trip
    assert session_keys.parse(q).tid == basht_threads.parse_tid(tid)


def test_hq_agent_keys_share_the_shape_but_never_match_mains():
    tid = TIDS[2]
    k = session_keys.build("mizan", tid)
    assert k == f"agent:mizan:app:owner:{tid}" and not ENGINE_QUALIFIED.fullmatch(k)
    assert session_keys.thread_of_key(k) is None                    # never mapped to one of B4's (main's) conversations
    with pytest.raises(ValueError):
        session_keys.build("mizan", "legacy")                       # the legacy conversation is main's alone


def test_hook_and_channel_keys_are_never_app_keys():
    for k in ("hook:hq:abc", "agent:mizan:hook:hq:abc", "agent:main:whatsapp:direct:+9665", "agent:main:main", "app:owner:x"):
        assert not ENGINE_QUALIFIED.fullmatch(k) and not ENGINE_UNQUALIFIED.fullmatch(k)
        assert session_keys.thread_of_key(k) is None and not session_keys.is_app_key(k)
    assert session_keys.is_app_key("app:owner") and session_keys.is_app_key("agent:main:app:owner")
    assert not session_keys.is_app_key("hook:hq:abc")
