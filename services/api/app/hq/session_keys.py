"""One session-key convention for app threads (B4) and HQ multi-agent sessions: `agent:<agentId>:app:<threadId>`.

  agent:main:app:owner        the existing owner app session (legacy thread; never renamed, never reused for anything else)
  agent:main:app:<threadId>   a B4 independent conversation with BASHT
  agent:mizan:app:<threadId>  an app thread with another agent (HQ), same shape

Rules shared by B4 and HQ (docs/hq/HQ-CONTROL-PLANE-COORDINATION.md §4):
  * agentId: the HQ registry id grammar [a-z][a-z0-9_-]{1,31}; threadId: [a-z0-9][a-z0-9-]{2,63} (a lowercase UUID fits);
  * the server builds keys; a client never sends a free-form key (no arbitrary engine session ids);
  * `owner` as a threadId is reserved for the legacy session of agent `main`;
  * WhatsApp/other channel sessions (agent:main:whatsapp:...) are never produced or parsed as app keys.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

AGENT_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")
THREAD_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")
LEGACY_THREAD = "owner"
_KEY_RE = re.compile(r"agent:([a-z][a-z0-9_-]{1,31}):app:([a-z0-9][a-z0-9-]{2,63})")


@dataclass(frozen=True)
class AppSessionKey:
    agent_id: str
    thread_id: str

    def __str__(self) -> str:
        return f"agent:{self.agent_id}:app:{self.thread_id}"

    @property
    def is_legacy_owner_thread(self) -> bool:
        return self.agent_id == "main" and self.thread_id == LEGACY_THREAD


def build(agent_id: str, thread_id: str) -> str:
    if not AGENT_RE.fullmatch(agent_id) or agent_id == "owner":
        raise ValueError("invalid agent id")
    if not THREAD_RE.fullmatch(thread_id):
        raise ValueError("invalid thread id")
    if thread_id == LEGACY_THREAD and agent_id != "main":
        raise ValueError("thread id 'owner' is reserved for the legacy main session")
    return str(AppSessionKey(agent_id, thread_id))


def parse(key: str) -> AppSessionKey:
    m = _KEY_RE.fullmatch(key) if isinstance(key, str) else None
    if not m:
        raise ValueError("not an app session key")
    agent_id, thread_id = m.group(1), m.group(2)
    build(agent_id, thread_id)  # same rules both ways
    return AppSessionKey(agent_id, thread_id)
