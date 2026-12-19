"""Report Ultron's live voice / command activity to the local server.

The desktop ears (wake word + transcription + brain stream) and the cursor HUD
(quick prompt) both post small JSON snapshots to ``POST /v1/ultron/voice/event``.
``GET /v1/ultron/events`` returns the latest snapshot under ``"voice"``, so the
cursor orb and bubble follow the same wake-word conversation and tool steps as
Ultron itself (listening -> thinking -> acting -> ready / error), instead of an
isolated chat loop.

Everything here is fire-and-forget and best-effort: a missing server never
blocks the microphone, the stream reader or the HUD.  No API keys are read or
sent; the request only carries the state words and the turn's own text.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import httpx

# Cursor HUD states, in lifecycle order.
STATES = ("idle", "listening", "thinking", "acting", "ready", "error")


class VoiceLink:
    """Coalescing background poster for ``POST /v1/ultron/voice/event``.

    ``post()`` never blocks.  A single daemon thread sends the latest snapshot;
    quick bursts of the same state (streamed reply deltas) are coalesced within
    ``min_gap`` seconds so the last text wins and the server sees one update per
    ~frame instead of one per token.  State changes are sent immediately.
    """

    def __init__(
        self,
        source: str,
        api: str | Callable[[], str],
        min_gap: float = 0.12,
    ) -> None:
        self.source = str(source)[:16]
        self._api = api if callable(api) else (lambda: str(api))
        self._min_gap = max(0.0, float(min_gap))
        self._cond = threading.Condition()
        self._pending: dict[str, Any] | None = None
        self._has_pending = False
        self._stop = False
        self._thread = threading.Thread(
            target=self._run, name=f"ultron-voice-{self.source}", daemon=True
        )
        self._thread.start()

    def post(
        self,
        state: str,
        *,
        wake: bool = False,
        transcript: str = "",
        reply: str = "",
        tool: str = "",
        detail: str = "",
    ) -> None:
        """Queue a snapshot of the current voice / command state."""
        if state not in STATES:
            state = "error"
        event = {
            "source": self.source,
            "state": state,
            "wake": bool(wake),
            "transcript": str(transcript or "")[-600:],
            "reply": str(reply or "")[-4000:],
            "tool": str(tool or "")[:48],
            "detail": str(detail or "")[:160],
        }
        with self._cond:
            self._pending = event
            self._has_pending = True
            self._cond.notify_all()

    def stop(self, timeout: float = 1.0) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _run(self) -> None:
        client = httpx.Client(timeout=httpx.Timeout(2.0, connect=0.5))
        last_state, last_at = "", 0.0
        try:
            while True:
                with self._cond:
                    while not self._has_pending and not self._stop:
                        self._cond.wait(0.5)
                    if self._stop and not self._has_pending:
                        return
                    pending = self._pending or {}
                    if pending.get("state") == last_state and self._min_gap:
                        wait = self._min_gap - (time.monotonic() - last_at)
                        if wait > 0:
                            self._cond.wait(wait)  # let streamed deltas coalesce
                    if not self._has_pending:
                        if self._stop:
                            return
                        continue
                    event = self._pending
                    self._pending = None
                    self._has_pending = False
                try:
                    url = f"{self._api().rstrip('/')}/v1/ultron/voice/event"
                    client.post(url, json=event)
                except Exception:
                    pass  # best effort: the server may be starting or stopped
                last_state, last_at = event["state"], time.monotonic()
        finally:
            client.close()
