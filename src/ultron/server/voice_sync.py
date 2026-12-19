"""Live voice / command activity shared by the desktop ears, HUDs and cursor HUD.

The desktop app posts snapshots to ``POST /v1/ultron/voice/event`` (wake word,
live transcript, brain tool steps, final reply).  ``GET /v1/ultron/events``
returns the latest snapshot under ``"voice"`` with a monotonic ``"seq"``, so the
cursor companion can poll the existing events endpoint and mirror the same
wake-word turn as a floating HUD instead of running its own chat loop.
"""

from __future__ import annotations

import threading
import time
from typing import Any

# Cursor HUD states, in lifecycle order.
STATES = ("idle", "listening", "thinking", "acting", "ready", "error")

# A transient state whose reporter stopped refreshing (crash, unplugged mic,
# stopped desktop app) decays to idle so every HUD lets go.
_TTL = {"listening": 45.0, "thinking": 210.0, "acting": 210.0}

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {
    "seq": 0,
    "state": "idle",
    "wake": False,
    "transcript": "",
    "reply": "",
    "tool": "",
    "detail": "",
    "source": "",
    "at": 0.0,
}


def _clip(value: Any, limit: int) -> str:
    return str(value or "")[:limit]


def _decay(now: float) -> None:
    ttl = _TTL.get(_STATE["state"])
    if ttl is not None and _STATE["at"] and now - _STATE["at"] > ttl:
        _STATE.update(
            state="idle",
            wake=False,
            reply="",
            tool="",
            detail="",
            source="timeout",
            at=now,
        )
        _STATE["seq"] += 1


def update(fields: dict[str, Any]) -> dict[str, Any]:
    """Store one snapshot from a voice/wake-word/command reporter."""
    state = str(fields.get("state") or "").strip().lower()
    if state not in STATES:
        state = "error"
    now = time.time()
    with _LOCK:
        _STATE.update(
            seq=_STATE["seq"] + 1,
            state=state,
            wake=bool(fields.get("wake")),
            transcript=_clip(fields.get("transcript"), 600),
            reply=_clip(fields.get("reply"), 4000),
            tool=_clip(fields.get("tool"), 48),
            detail=_clip(fields.get("detail"), 160),
            source=_clip(fields.get("source"), 16),
            at=now,
        )
        return dict(_STATE)


def snapshot() -> dict[str, Any]:
    """The current snapshot (a copy; callers may keep or mutate it)."""
    with _LOCK:
        _decay(time.time())
        return dict(_STATE)
