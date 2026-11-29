from unittest.mock import Mock

import httpx

from rp1_monitor.logging_setup import ErrorThrottle, configure
from rp1_monitor.relay import RelayRuntime


def test_receive_throttles_disconnects(tmp_path):
    hub = configure("station", tmp_path)
    cursor = hub.seq
    relay = object.__new__(RelayRuntime)
    now = [0]
    relay._error_throttle = ErrorThrottle(clock=lambda: now[0])
    relay.settings = Mock(robot_id="test")
    relay.receive_once = Mock(side_effect=httpx.ConnectError("test offline"))
    relay.stop_event = Mock()
    relay.stop_event.is_set.side_effect = [False, False, False, True]
    relay.stop_event.wait.side_effect = lambda _: now.__setitem__(0, now[0]+30)
    relay.receive()
    rows = hub.since(cursor, "WARNING", "test", "relay")
    assert [r["suppressed"] for r in rows] == [0, 1]
    assert {r["exc_type"] for r in rows} == {"ConnectError"}
