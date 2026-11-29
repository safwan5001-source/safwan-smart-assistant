"""P2 Track C, item 4 (control-plane side): optional per-agent HMAC sub-keys for TD-A agents.

HQ_TDA_KEY_MODE = domain (default) | optional | required; per-agent keys HQ_GATEWAY_TDA_SECRET_<AGENT> (+ _PREVIOUS). An agent key
signs under the context basht-hq-gw-agent-v1 and verifies only for its own agent. Backward compatible: unset = R1.3 behaviour.
"""
import uuid
from datetime import datetime, timezone

import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import BROKER_SECRET, P, TDA_SECRET, TDB_SECRET, code, ok, seed

MIZAN_KEY = "hq-test-agent-key-mizan-0123456789abcdef-0123"
MAIN_KEY = "hq-test-agent-key-main-0123456789abcdef-01234"


def _event_body(agent):
    return {"agent_id": agent, "provider": "openai", "model": "sim-gpt-s", "input_tokens": 10, "request_id": "r" + uuid.uuid4().hex,
            "ts": datetime.now(timezone.utc).isoformat()}


def _usage(hq, agent, **kw):
    return hq.agent(agent, f"{P}/usage/model-events", _event_body(agent), auto_session=False, **kw)


@pytest.fixture
def keys(monkeypatch, hq_env):
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET_MIZAN", MIZAN_KEY)
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET_MAIN", MAIN_KEY)
    return monkeypatch


def test_default_mode_is_the_single_domain_key_and_ignores_agent_keys(hq, keys):
    seed(hq)
    assert ok(_usage(hq, "mizan"))["key_scope"] == "domain"
    assert _usage(hq, "mizan", agent_secret=MIZAN_KEY).status_code == 401


def test_optional_mode_accepts_both_and_records_which_signed(hq, keys):
    keys.setenv("HQ_TDA_KEY_MODE", "optional")
    seed(hq)
    assert ok(_usage(hq, "mizan", agent_secret=MIZAN_KEY))["key_scope"] == "agent"
    assert ok(_usage(hq, "mizan"))["key_scope"] == "domain"
    assert ok(_usage(hq, "mimar"))["key_scope"] == "domain"                 # no key of its own: the domain key
    assert _usage(hq, "main", agent_secret=MIZAN_KEY).status_code == 401    # mizan's key never signs for main
    assert _usage(hq, "mimar", agent_secret=MIZAN_KEY).status_code == 401
    # the agent key under the DOMAIN context (or vice versa) does not verify: the contexts are separated
    assert _usage(hq, "mizan", secret=MIZAN_KEY).status_code == 401
    assert _usage(hq, "mizan", agent_secret=TDA_SECRET).status_code == 401


def test_required_mode_binds_every_td_a_agent_to_its_own_key(hq, keys):
    seed(hq)                                    # seeding is the owner's (BFF signature), unaffected by the mode
    keys.setenv("HQ_TDA_KEY_MODE", "required")
    assert _usage(hq, "mizan").status_code == 401                            # the domain key no longer signs TD-A calls
    assert ok(_usage(hq, "mizan", agent_secret=MIZAN_KEY))["key_scope"] == "agent"
    assert ok(_usage(hq, "main", agent_secret=MAIN_KEY))["key_scope"] == "agent"
    r = _usage(hq, "mimar")
    assert r.status_code == 503 and code(r) == "hq_gateway_unconfigured"   # fail closed: an agent without its key
    assert _usage(hq, "miyar", gw="TD-A", agent_secret=MIZAN_KEY).status_code == 401
    # TD-B and the broker are unchanged
    assert ok(_usage(hq, "miyar"))["key_scope"] == "domain"
    assert hq.broker("mizan", f"{P}/preflight", {"agent_id": "mizan", "tenant_id": "alpha"}, auto_session=False).status_code == 403


def test_rotation_and_key_hygiene(hq, keys):
    keys.setenv("HQ_TDA_KEY_MODE", "optional")
    seed(hq)
    keys.setenv("HQ_GATEWAY_TDA_SECRET_MIZAN_PREVIOUS", MIZAN_KEY)
    keys.setenv("HQ_GATEWAY_TDA_SECRET_MIZAN", "hq-test-agent-key-mizan-ROTATED-0123456789ab")
    assert ok(_usage(hq, "mizan", agent_secret=MIZAN_KEY))["key_scope"] == "agent"      # previous key during rotation
    for bad in (TDA_SECRET, TDB_SECRET, BROKER_SECRET, MAIN_KEY, "short"):
        keys.setenv("HQ_GATEWAY_TDA_SECRET_MIZAN", bad)
        keys.delenv("HQ_GATEWAY_TDA_SECRET_MIZAN_PREVIOUS", raising=False)
        r = _usage(hq, "mizan", agent_secret=bad)
        assert r.status_code == 503 and code(r) == "hq_gateway_unconfigured", bad
    keys.setenv("HQ_GATEWAY_TDA_SECRET_MIZAN", MIZAN_KEY)
    keys.setenv("HQ_TDA_KEY_MODE", "sometimes")
    assert code(_usage(hq, "mizan")) == "hq_gateway_unconfigured"
    keys.setenv("HQ_TDA_KEY_MODE", "domain")
    # a domain key equal to an agent key is refused for the domain too (no two principals may share a key)
    keys.setenv("HQ_GATEWAY_TDA_SECRET_MIMAR", TDA_SECRET)
    assert code(_usage(hq, "mizan")) == "hq_gateway_unconfigured"
