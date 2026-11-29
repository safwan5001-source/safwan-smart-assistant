"""One session-key convention for app threads (P2-B4) and HQ multi-agent app sessions - aligned with what B4 ACTUALLY shipped.

P2-B4 (origin/main 5809481 / 0e03b24; engine `src/thread-keys.js`, sha256 b9aea25e...) defines the thread id and BOTH key forms:

  tid           "legacy" | exactly 32 lowercase hex (a UUID without dashes)          app/basht_threads.py LEGACY_TID / TID_RE
  qualified     agent:main:app:owner              the legacy owner conversation (never renamed, never reused)
                agent:main:app:owner:<32 hex>     an independent conversation       (chat.history, sessions.*, models.list)
  unqualified   app:owner | app:owner:<32 hex>    the same, for the write link       (chat.send / chat.abort)

The API never builds an engine key itself: it sends the tid and the engine bridge builds both forms (`threadKeys(tid)`), and it maps
an engine-reported key back with `threadOfKey(key)`. HQ follows the same shape (R1's draft `agent:<agentId>:app:<threadId>` with a
dashed UUID was never deployed and is withdrawn: it did not match B4):

  agent:<agentId>:app:owner:<32 hex>   an app conversation of the owner with another HQ agent (future; same tid grammar)

Rules shared by B4 and HQ (docs/hq/HQ-CONTROL-PLANE-COORDINATION.md §4):
  * agentId: the HQ registry grammar [a-z][a-z0-9_-]{1,31}, never `owner`; tid: "legacy" or 32 lowercase hex, refused, never repaired;
  * "legacy" exists only for agent `main` (B4's one legacy row, fixed id 6c656761-6379-4000-8000-000000000000);
  * the server builds keys; a client never sends a free-form key; nothing is lowercased or trimmed (the engine merges unqualified
    keys case-insensitively and an uppercase qualified key hangs a request, B4 lab E1);
  * WhatsApp / channel sessions (agent:main:whatsapp:...) and HQ hook sessions (hook:hq:<id>, agent:<a>:hook:hq:<id>) are never
    produced or parsed as app keys.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

AGENT_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")
TID_RE = re.compile(r"[0-9a-f]{32}")                  # == app.basht_threads.TID_RE == engine TID_RE
LEGACY_TID = "legacy"                                 # == app.basht_threads.LEGACY_TID == engine LEGACY_TID
OWNER_SEGMENT = "app:owner"                           # the engine's LEGACY_UNQUALIFIED
_QUALIFIED_RE = re.compile(r"agent:([a-z][a-z0-9_-]{1,31}):app:owner(?::([0-9a-f]{32}))?")
_UNQUALIFIED_RE = re.compile(r"app:owner(?::([0-9a-f]{32}))?")   # == engine UNQUALIFIED_THREAD_KEY_RE


@dataclass(frozen=True)
class AppSessionKey:
    agent_id: str
    tid: str                                          # "legacy" or 32 hex

    def __str__(self) -> str:
        return build(self.agent_id, self.tid)

    @property
    def unqualified(self) -> str:
        return unqualified(self.tid)

    @property
    def is_legacy_owner_thread(self) -> bool:
        return self.agent_id == "main" and self.tid == LEGACY_TID


def parse_tid(tid: object) -> str:
    if isinstance(tid, str) and (tid == LEGACY_TID or TID_RE.fullmatch(tid)):
        return tid
    raise ValueError("invalid thread id")


def _check(agent_id: object, tid: object) -> tuple[str, str]:
    if not isinstance(agent_id, str) or not AGENT_RE.fullmatch(agent_id) or agent_id == "owner":
        raise ValueError("invalid agent id")
    t = parse_tid(tid)
    if t == LEGACY_TID and agent_id != "main":
        raise ValueError("the legacy conversation belongs to agent main only")
    return agent_id, t


def build(agent_id: str, tid: str) -> str:
    """The qualified key (what B4's engine uses for history / sessions.*). The ONLY HQ builder of app keys."""
    a, t = _check(agent_id, tid)
    return f"agent:{a}:{OWNER_SEGMENT}" if t == LEGACY_TID else f"agent:{a}:{OWNER_SEGMENT}:{t}"


def unqualified(tid: str) -> str:
    """The write-link form of main's conversation (engine threadKeys(tid).unqualified)."""
    t = parse_tid(tid)
    return OWNER_SEGMENT if t == LEGACY_TID else f"{OWNER_SEGMENT}:{t}"


def parse(key: str) -> AppSessionKey:
    """A qualified app key -> (agent, tid); anything else (channel, hook, unqualified, old R1 draft form) is refused."""
    m = _QUALIFIED_RE.fullmatch(key) if isinstance(key, str) else None
    if not m:
        raise ValueError("not an app session key")
    a, t = _check(m.group(1), m.group(2) or LEGACY_TID)
    return AppSessionKey(a, t)


def thread_of_key(key: str) -> str | None:
    """Mirror of the engine's threadOfKey: the tid of a qualified key of agent `main`, else None."""
    try:
        k = parse(key)
    except ValueError:
        return None
    return k.tid if k.agent_id == "main" else None


def is_app_key(key: str) -> bool:
    return isinstance(key, str) and (_QUALIFIED_RE.fullmatch(key) is not None or _UNQUALIFIED_RE.fullmatch(key) is not None)
