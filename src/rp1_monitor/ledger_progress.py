"""Scoped progress for one native sync job. No Qt objects or stored user data."""

import logging
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

_active = ContextVar("ledger_progress", default=None)


class Progress:
    def __init__(self, send, cancelled):
        self.send = send
        self.cancelled = cancelled
        self.start = self.last = time.monotonic()
        self.emitted = 0
        self.phase = ""
        self.stats = Counter()

    def update(self, phase, text, preview=None, force=False):
        if self.cancelled():
            from .platform_client import NativePlatformError

            raise NativePlatformError("cancelled")
        now = time.monotonic()
        change = self.phase != phase
        if change:
            if self.phase:
                self.stats[self.phase + "_ms"] += round((now - self.last) * 1000)
            self.phase, self.last = phase, now
        if text and (force or change or now - self.emitted >= 0.15):
            self.send(text, preview)
            self.emitted = now


@contextmanager
def track(send, cancelled):
    progress = Progress(send, cancelled)
    token = _active.set(progress)
    ok = False
    try:
        yield
        ok = True
    finally:
        _active.reset(token)
        end = time.monotonic()
        if progress.phase:
            progress.stats[progress.phase + "_ms"] += round((end - progress.last) * 1000)
        progress.stats["total_ms"] = round((end - progress.start) * 1000)
        detail = " ".join(f"{k}={v}" for k, v in progress.stats.items())
        logging.getLogger("rp1.platform").info(
            "ledger.sync", extra={"detail": f"ledger.sync {uuid4().hex[:10]} ok={int(ok)} {detail}"}
        )


def stage(phase, text, preview=None, *, force=False):
    if job := _active.get():
        job.update(phase, text, preview, force)


def count(name, value=1):
    if job := _active.get():
        job.stats[name] += value
