import asyncio
import json
import logging
import stat

from rp1_monitor.logging_setup import ErrorThrottle, configure, registry


def test_files_scrub_strict_rotate_and_filter(tmp_path):
    hub = configure("station", tmp_path)
    registry.add("fixture-only-opaque")
    start = hub.seq
    logger = logging.getLogger("rp1.relay")
    private = ["fixture-only-opaque", "p-word", "t_val", "potato", "cookieval", "pgword", "with space"]
    detail = """fixture-only-opaque passwd=p-word Authorization: Bearer t_val rp1_csrf=cookieval postgresql://u:pgword@db {"api-key":"with space"} secret=potato"""
    try:
        raise ValueError(detail)
    except ValueError:
        logger.warning("relay.test", exc_info=True, extra={"detail": detail, "robot_id": "R1"})
    file = tmp_path / "station.jsonl"
    raw = file.read_text()
    assert not any(s in raw for s in private)
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    item, = hub.since(start, "WARNING", "R1", "relay", "ValueError")
    assert item["exc_type"] == "ValueError" and item["traceback"]
    assert not hub.since(start, "ERROR")
    next(h for h in logging.getLogger("rp1").handlers if hasattr(h, "maxBytes")).maxBytes = 2
    logger.info("relay.rotate")
    assert (tmp_path / "station.jsonl.1").is_file()
    configure("station", tmp_path, strict=True)
    try:
        raise ValueError("strict body")
    except ValueError:
        logger.exception("relay.strict", extra={"detail": "strict body"})
    row = json.loads(file.read_text().splitlines()[-1])
    assert "strict body" not in str(row)
    assert row["message"] == row["exc_message"] == ""


def test_async_subscription_from_thread_and_throttle(tmp_path):
    hub = configure("desktop", tmp_path)
    async def subscribe():
        queue = hub.subscribe()
        await asyncio.to_thread(logging.getLogger("rp1.desktop").info, "desktop.background")
        assert (await asyncio.wait_for(queue.get(), 1))["event"] == "desktop.background"
        hub.unsubscribe(queue)
    asyncio.run(subscribe())
    now = [100]
    clock = ErrorThrottle(clock=lambda: now[0])
    assert clock.allow("x", OSError) == 0
    assert clock.allow("x", OSError) is None
    now[0] += 60
    assert clock.allow("x", OSError) == 1
