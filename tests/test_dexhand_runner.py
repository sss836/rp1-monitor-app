"""Robot supervisor regressions, using a virtual clock and a synthetic SDK process."""
import signal
from types import SimpleNamespace

import pytest

from rp1_monitor import dexhand_runner as runner
from rp1_monitor.dexhand_capture import Capture
from rp1_monitor.dexhand_test import evaluate


@pytest.mark.parametrize("case", ["cycle", "reconfigure", "cancel", "feedback_lost", "wrong_side", "lost_disable"])
def test_owned_wave_lifecycle(monkeypatch, case):
    clock = [3000.0]
    wave = {"launched": None, "stopped": None}
    check = Capture("left")
    phases = []

    def tick(readers, writers, errors, timeout):
        clock[0] += .01
        return readers, [], []

    def read_side(bus, side):
        assert (bus, side) == ("can0", "left")
        if case == "wrong_side":
            raise ValueError("身份不匹配")

    class SDK:
        returncode = None

        def __init__(self, argv, **kwargs):
            assert argv == ["/opt/roboparty/bin/rphand_wave_demo", "--interface", "can0", "--node-id", "1"]
            assert check.data["baseline"] and wave["launched"] is None
            wave["launched"] = clock[0]

        def poll(self):
            return self.returncode

        def send_signal(self, sig):
            assert sig == signal.SIGINT
            wave["stopped"] = clock[0]
            self.returncode = 130

        def wait(self, timeout):
            assert self.returncode == 130
            return self.returncode

    def heartbeat():
        if case == "cancel" and wave["launched"] is not None and clock[0] - wave["launched"] > 1:
            raise InterruptedError("上位机心跳中断")

    def feed(sock, cap):
        import struct

        from rp1_monitor.dexhand_test import _wave
        ts = clock[0]
        moving = wave["launched"] is not None and wave["stopped"] is None
        startup = .26 if case == "reconfigure" else .01
        elapsed = ts - wave["launched"] - startup if moving else 0
        if moving and case == "reconfigure" and elapsed < 0:
            return
        if case == "feedback_lost" and moving and elapsed > .4:
            return
        pos = [round(x) for x in _wave(max(0, min(elapsed, 10)))]
        frame = bytearray(64)
        frame[:2] = bytes((0x50, 8))
        for i, value in enumerate(pos):
            struct.pack_into("<H", frame, 2 + 6 * i, value)
        cap.feed(ts, 0x481, frame, False)
        stat = 0x11 if moving or (case == "lost_disable" and wave["stopped"]) else 0
        cap.feed(ts, 0x481, bytes([0x5a, 6] + [stat, 0] * 6), False)
        if moving:
            cap.feed(ts, 0x501, b"\x02\x06" + struct.pack("<6H", *pos), True)

    monkeypatch.setattr(runner, "verify_hand", read_side)
    monkeypatch.setattr(runner, "read_state", lambda bus, c: None)
    monkeypatch.setattr(runner, "check_idle", lambda: None)
    monkeypatch.setattr(runner, "select", SimpleNamespace(select=tick))
    monkeypatch.setattr(runner, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]))
    monkeypatch.setattr(runner, "drain_feedback", feed)
    monkeypatch.setattr(runner.subprocess, "Popen", SDK)
    if case in ("wrong_side", "lost_disable"):
        with pytest.raises(ValueError, match="身份|失能"):
            runner.run_cycle(None, check, SimpleNamespace(poll=heartbeat), phases.append)
        assert (wave["launched"] is None) == (case == "wrong_side")
        return
    data = runner.run_cycle(None, check, SimpleNamespace(poll=heartbeat), phases.append)
    assert data["disabled"]
    if case in ("cycle", "reconfigure"):
        assert 10 <= wave["stopped"] - wave["launched"] < 10.4
        assert phases == ["checking", "homing", "moving", "stopping"]
        assert evaluate(data)[0] == "通过"
    else:
        assert wave["stopped"] - wave["launched"] < 1.1
        assert evaluate(data)[0] == "待复核"


def test_eof_stops_immediately_and_missing_heartbeat_expires():
    import os
    with os.fdopen((fds := os.pipe())[0], "rb") as stream:
        control = runner.Controller(stream)
        with os.fdopen(fds[1], "wb", buffering=0) as writer:
            writer.write(b".")
            control.poll()
            control.last -= runner.LEASE + 1
            with pytest.raises(InterruptedError, match="心跳"):
                control.poll()
        with pytest.raises(InterruptedError, match="断开"):
            control.poll()
