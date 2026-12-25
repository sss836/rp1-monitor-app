"""Synthetic CAN-FD replay only. No SDK commands are sent to hardware."""

import json
import math
import struct
from copy import deepcopy

import pytest

from rp1_monitor.dexhand_capture import Capture
from rp1_monitor.dexhand_test import evaluate
from rp1_monitor.factory_store import FactoryStore


def example_positions(t):
    if t < 4:
        angles = [0] * 6
        angles[int(t >= 2)] = round(10000 * math.sin(math.pi * t / 2) ** 2)
        return angles
    t -= 4
    gain = 6000 * math.sin(math.pi * min(t, 6 - t, 1) / 2) ** 2
    return [0, 0] + [round(gain * math.sin(math.pi * t + i * math.pi / 4) ** 2) for i in range(4)]


def status(check, t, value, fault=0):
    check.feed(t, 0x481, bytes([0x5A, 6] + [value, fault] * 6), False)


def positions(check, t, values, local=False):
    data = bytearray(64)
    data[0:2] = bytes([0x50, 6])
    for i, val in enumerate(values):
        struct.pack_into("<H", data, 2 + i * 6, val)
    check.feed(t, 0x481, data, local)


def replay(side="left", stopped_axis=None, swapped=False, gap=False, disable=True):
    check = Capture(side)
    positions(check, 0, [0] * 6)
    status(check, 0.01, 0)
    for n in range(502):
        t = round(n * 0.02, 3)
        if gap and 2.2 < t < 2.5:
            continue
        pose = example_positions(t % 10)
        actual = example_positions(max(0, t - 0.06) % 10)
        if stopped_axis is not None:
            actual[stopped_axis] = 0
        if swapped:
            actual[2], actual[4] = actual[4], actual[2]
        status(check, 1 + t, 0x11)
        positions(check, 1 + t + 0.0001, actual)
        check.feed(1 + t + 0.0002, 0x501, b"\x02\x06" + struct.pack("<6H", *pose), True)
    if disable:
        status(check, 11.05, 0)
    return check.finish("finished" if disable else "timeout")


def test_wave_and_incomplete_evidence():
    data = replay()
    assert evaluate(data)[0] == "通过"
    assert len(data["samples"]) < 230 and data["disabled"]
    assert "食指" in evaluate(replay(stopped_axis=2))[1]
    assert evaluate(replay(swapped=True))[0] == "不通过"
    assert evaluate(replay(gap=True))[0] == "待复核"
    assert evaluate(replay(disable=False))[0] == "待复核"
    truncated = deepcopy(data)
    truncated["samples"] = truncated["samples"][:20]
    assert evaluate(truncated)[0] == "待复核"
    wrong = deepcopy(data)
    wrong["samples"][60][1] = [10000] * 6
    assert evaluate(wrong)[0] == "待复核"


def test_completed_wave_passes_with_large_position_error_but_one_way_motion_fails():
    data = replay()
    for _, _, actual in data["samples"]:
        for axis in range(2, 6):
            actual[axis] += 2500
    assert evaluate(data)[0] == "通过"

    furthest = 0
    for _, _, actual in data["samples"]:
        furthest = max(furthest, actual[2])
        actual[2] = furthest
    verdict, reason = evaluate(data)
    assert verdict == "不通过" and "食指" in reason


def test_sdk_feedback_endpoints_and_unmapped_value():
    from rp1_monitor.dexhand_test import _sdk_position

    assert [_sdk_position(n) for n in (0, 10000, 10001, 19999, 20000, 20001, 65535)] == [
        0, 10000, 10000, 10000, 20000, 0, 0,
    ]
    capture = replay()
    for t, _, actual in capture["samples"]:
        if 2.08 <= t <= 2.22:
            actual[0] = 65535
    original = deepcopy(capture)
    assert evaluate(capture)[0] == "通过"
    assert capture == original
    capture["samples"][0][2][0] = 20000
    assert evaluate(capture)[0] == "待复核"
    for _, _, actual in capture["samples"]:
        actual[0] = 65535
    assert evaluate(capture)[0] == "不通过"


def test_saved_raw_position_review_preserves_evidence_and_annotations(tmp_path, monkeypatch):
    sn = "SYN-REVIEW"
    store = FactoryStore(tmp_path)
    try:
        store.set_model_dof(sn, 28)
        data = replay()
        for t, _, actual in data["samples"]:
            if 2.08 <= t <= 2.22:
                actual[0] = 65535
        saved = store.save_dexhand(sn, "SIM-01", "simulated", data)
        store.save_dexhand(sn, "SIM-01", "simulated", replay("right"))
        old = dict(saved, verdict="待复核", reason="实测位置超出 0～10000 有效行程", criterion="旧版规则")
        with store.db:
            store.db.execute("UPDATE dexhand_checks SET summary=? WHERE id=?", (json.dumps(old), saved["id"]))

        def hand_row():
            return next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-013")

        with monkeypatch.context() as patch:
            patch.setattr(store, "dexhand_history", lambda sn: [json.loads(row[0]) for row in store.db.execute(
                "SELECT summary FROM dexhand_checks WHERE sn=? ORDER BY rowid", (sn,))])
            row = hand_row()
            assert row["verdict"] == "待复核"
            store.save_report_edits(sn, [dict(row_key="SYS-013", source_token=row["source_token"],
                                             fields={"operator": "Tester", "notes": "原始备注"})])
        row = hand_row()
        assert row["verdict"] == "通过" and "原始轨迹复核" in row["actual_result"]
        assert row["operator"] == "Tester" and row["notes"] == "原始备注"
        raw = store.db.execute("SELECT summary,capture FROM dexhand_checks WHERE id=?", (saved["id"],)).fetchone()
        assert json.loads(raw["summary"]) == old and json.loads(raw["capture"]) == data
        # Missing final disable or a mismatched capture can never promote the archived run.
        for change in ({"disabled": False}, {"side": "right"}):
            with store.db:
                store.db.execute("UPDATE dexhand_checks SET capture=? WHERE id=?",
                                 (json.dumps(dict(data, **change)), saved["id"]))
            assert hand_row()["verdict"] == "待复核"
    finally:
        store.close()


def test_echo_and_unrelated_packets_do_not_establish_feedback():
    check = Capture("right")
    positions(check, 0, [0] * 6, local=True)
    check.feed(0.01, 0x481, bytes([0x5A, 6] + [0, 0] * 6), True)
    check.feed(0.02, 0x482, bytes([0x5A, 6] + [0, 0] * 6), False)
    check.feed(0.03, 0x481, bytes([0x5A, 6]), False)
    assert not check.data["baseline"]
    assert evaluate(check.finish("timeout"))[0] == "待复核"
    status(check, 0.04, 0, 3)
    assert check.complete and evaluate(check.finish("finished"))[0] == "不通过"


def test_archive_joins_only_same_robot_and_preserves_retests(tmp_path):
    store = FactoryStore(tmp_path)

    def row(sn):
        return next(r for r in store.report_rows(sn) if r["case_code"] == "SYS-013")

    try:
        assert row("SYN-24")["verdict"] == "不适用"
        sn = "SYN-28"
        store.set_model_dof(sn, 28)
        assert row(sn)["verdict"] == "未测试"
        store.save_dexhand(sn, "SIM-01", "simulated", replay())
        assert row(sn)["verdict"] == "待复核"
        with pytest.raises(ValueError):
            store.save_dexhand(sn, "OTHER", "simulated", replay("right"))
        store.save_dexhand(sn, "SIM-01", "simulated", replay("right", stopped_axis=5))
        assert row(sn)["verdict"] == "不通过" and "小指" in row(sn)["actual_result"]
        for kind in ("remote_estop", "battery_hot_swap"):
            store.save_functional_check(sn, kind, "pass", "模拟测试")
        assert store.results(sn)[3]["status"] == "fail"
        with pytest.raises(ValueError, match="灵巧手"):
            store.save_result(sn, 4, "pass")
        store.save_dexhand(sn, "SIM-01", "simulated", replay("right"))
        r = row(sn)
        assert r["verdict"] == "通过" and r["source_kind"] == "simulated"
        assert len(store.dexhand_history(sn)) == 3
        edit = dict(
            row_key=r["row_key"], source_token=r["source_token"], fields={"verdict": "不通过"}
        )
        with pytest.raises(ValueError):
            store.save_report_edits(sn, [edit])
        with pytest.raises(ValueError):
            store.set_model_dof(sn, 24)
        rows = store.results(sn)[3]["dexhand"]
        assert len(rows) == 3
        store.save_dexhand(sn, "SIM-01", "simulated", replay(disable=False))
        assert row(sn)["verdict"] == "待复核"
    finally:
        store.close()


def test_ssh_binds_observer_to_verified_robot(monkeypatch):
    import ast
    import json
    import shlex
    import threading
    from types import SimpleNamespace

    from rp1_monitor import dexhand_transport

    received = replay("right")
    stream = bytearray(
        ("\n".join(map(json.dumps, ("checking", "moving", "stopping", received))) + "\n").encode()
    )
    commands = []

    class Channel:
        closed = False

        def exec_command(self, command):
            commands.append(shlex.split(command))

        def sendall(self, heartbeat):
            assert heartbeat == b"."

        def settimeout(self, _):
            pass

        def recv_ready(self):
            return bool(stream)

        def recv(self, limit):
            block = bytes(stream[:limit])
            del stream[:limit]
            return block

        def exit_status_ready(self):
            return not stream

        def recv_exit_status(self):
            return 0

        def close(self):
            self.closed = True

    channel = Channel()
    tunnel = SimpleNamespace(
        transport=SimpleNamespace(open_session=lambda timeout: channel), url="http://localhost:1234"
    )
    ctx = dict(connected=True, robot_id="SYNTHETIC", tunnel=tunnel)
    identity = dict(robot_id="OTHER", source_kind="ros2")
    monkeypatch.setattr(
        dexhand_transport, "FactoryClient", lambda url: SimpleNamespace(probe=lambda: identity)
    )
    cancel = threading.Event()
    phases = []
    with pytest.raises(ValueError, match="身份"):
        dexhand_transport.observe(ctx, "", "right", cancel, phases.append)
    assert not commands
    identity["robot_id"] = "SYNTHETIC"
    assert dexhand_transport.observe(ctx, "", "right", cancel, phases.append) == received
    assert channel.closed and phases == ["checking", "moving", "stopping"]
    (argv,) = commands
    assert argv[:4] == ["/usr/bin/python3", "-B", "-u", "-c"] and argv[5] == "right" and json.loads(argv[6]) == {"mode": "probe"}
    tree = ast.parse(argv[4])
    # The two fixed SDO identity reads run on the robot before its SDK is started.
    assert any(isinstance(node, ast.FunctionDef) and node.name == "verify_hand" for node in ast.walk(tree))
    assert "rphand_wave_demo" in argv[4] and "rphand_read_state" in argv[4]
