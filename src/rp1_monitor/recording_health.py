"""Bounded recording diagnostics. Never retain frames, URLs or exception objects."""

import logging
import threading
from datetime import datetime, timezone
from hashlib import sha256

from .logging_setup import ErrorThrottle, new_incident


class RecordingHealth:
    def __init__(self):
        self._states = {}
        self._lock = threading.Lock()
        self._throttle = ErrorThrottle()

    def snapshot(self):
        with self._lock:
            return {key: dict(value) for key, value in self._states.items()}

    def failed(self, phase, recording_id, exc):
        now = datetime.now(timezone.utc).isoformat()
        key = sha256(str(recording_id).encode()).hexdigest()[:12] if recording_id else ""
        category = type(exc).__name__
        with self._lock:
            state = self._states.setdefault(phase, {})
            if not state.get("consecutive") or state.get("record") != key:
                state.update(
                    first=now, consecutive=0, incident=new_incident(), record=key, recovered=None
                )
            state.update(last_error=now, consecutive=state["consecutive"] + 1, category=category)
            incident = state["incident"]
            count = state["consecutive"]
        suppressed = self._throttle.allow(phase, category)
        if suppressed is not None:
            # Keep the original type and stack without connection-string text.
            logging.getLogger("rp1.recording").warning(
                "recording." + phase + "_failed",
                exc_info=(type(exc), None, exc.__traceback__),
                extra={
                    "detail": f"record={key} consecutive={count}",
                    "incident": incident,
                    "code": category,
                    "suppressed": suppressed,
                },
            )
        return incident, count

    def succeeded(self, phase):
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            state = self._states.setdefault(phase, {})
            recovered = state.get("consecutive", 0)
            if recovered:
                state.update(recovered=now)
            state.update(last_success=now, consecutive=0)
            incident = state.get("incident")
        if recovered:
            logging.getLogger("rp1.recording").info(
                "recording." + phase + "_recovered",
                extra={"detail": f"after={recovered}", "incident": incident},
            )
