"""Transaction-bound HQ principal scope (the HQ counterpart of app/db/scope.py).

The verified principal (owner, TD-A/TD-B gateway agent, or the BROKER acting for a TD-A agent) is written with set_config(..., true): it cannot outlive the transaction (safe behind transaction pooling)
and every RLS policy / SECURITY DEFINER function in schema `hq` reads it. Only app/hq/auth.py produces a Principal, so request data
never reaches these settings. The registry half of the gateway binding (agent's trust_domain must equal the calling gateway) is
checked here, inside the same transaction.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from .auth import OVERSIGHT_AGENTS, Principal, assertion_allowed


class ScopeRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@contextmanager
def hq_transaction(conn: psycopg.Connection, principal: Principal, *, statement_timeout_ms: int = 5000) -> Iterator[psycopg.Connection]:
    if not 100 <= statement_timeout_ms <= 60000:
        raise ValueError("statement timeout out of bounds")
    with conn.transaction():
        if principal.is_owner:
            conn.execute("SELECT set_config('hq.principal', 'owner', true), set_config('hq.agent_id', '', true),"
                         " set_config('hq.gateway', '', true), set_config('hq.owner_ref', %s, true)",
                         (str(principal.account_id) if principal.account_id else "",))
        elif principal.is_dispatcher:
            # Phase 4 (M9): the dispatcher's own narrow SQL principal (migrations_hq/0011): no agent, no gateway, no owner ref
            conn.execute("SELECT set_config('hq.principal', 'dispatcher', true), set_config('hq.agent_id', '', true),"
                         " set_config('hq.gateway', '', true), set_config('hq.owner_ref', '', true)")
        else:
            if principal.gateway is None or principal.agent_id is None or not assertion_allowed(principal.gateway, principal.agent_id):
                raise ScopeRefused("agent_not_in_gateway_domain")
            if principal.kind not in ("agent", "broker") or (principal.is_broker and principal.gateway != "TD-A"):
                raise ScopeRefused("agent_not_in_gateway_domain")   # the broker only ever executes for TD-A agents
            conn.execute("SELECT set_config('hq.principal', %s, true), set_config('hq.agent_id', %s, true),"
                         " set_config('hq.gateway', %s, true), set_config('hq.owner_ref', '', true)",
                         (principal.kind, principal.agent_id, principal.gateway))
            row = conn.execute("SELECT trust_domain FROM hq.agents WHERE agent_id = %s", (principal.agent_id,)).fetchone()
            if row is None or row[0] != principal.gateway:
                raise ScopeRefused("agent_not_in_gateway_domain")
            if (principal.agent_id in OVERSIGHT_AGENTS) != (principal.gateway == "TD-B"):  # belt and braces
                raise ScopeRefused("agent_not_in_gateway_domain")
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{statement_timeout_ms}ms",))
        yield conn
