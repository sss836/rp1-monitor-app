"""Dual-source fixture tests. No actual controller, robot, ROS writer or ADB connection."""
import json
import struct
from copy import deepcopy

import pytest
from gamepad_fixtures import Simulated, passing_pad, sample
from test_interactive_head import CYCLE, ROBOT, SN, VERSIONS
from test_interactive_head import store as store

from rp1_monitor import head_gamepad as pad
from rp1_monitor import head_joy_nx as nx
from rp1_monitor import interactive_head as records


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("optional,total", [([], 22), ([8, 9, 10], 25), (list(range(6, 11)), 27)])
def test_each_control_requires_both_changes_and_both_releases(reverse, optional, total):
    data = Simulated(optional).all(reverse=reverse)
    assert pad.validate(data, VERSIONS) == data
    assert pad.verdict(data) == "pass" and pad.counts(data) == (total, 0, total)
    assert len(list(pad.lines(data))) == 27
    assert sum(r[4] == "未提供此键" for r in pad.lines(data)) == 27 - total
    assert data["rows"]["lt"]["mid"] and data["rows"]["rt"]["mid"]
    assert data["rows"]["rx+"]["nx"] > 0 and data["rows"]["rx-"]["rk"] < 0
    assert all(row["nx_up"] and row["rk_up"] and row["paired"] for row in data["rows"].values())


def test_nx_raw_linux_buttons_hat_axes_and_trigger_signs(monkeypatch):
    keys = sum(1 << i for i in (304, 307, 312, 314, 316, 318))
    values = {0: -32768, 1: -32768, 2: 255, 3: 32767, 4: 32767, 5: 0, 16: -1, 17: 1}

    def ioctl(fd, req, buf):
        assert fd == 42
        if req == 0x80604518:
            return keys.to_bytes(96, "little")
        i = req - 0x80184540
        lo, hi = (0, 255) if i in (2, 5) else (-32768, 32767)
        return struct.pack("6i", values[i], lo, hi, 0, 0, 0)

    monkeypatch.setattr(nx.fcntl, "ioctl", ioctl)
    raw = nx.snapshot(42, 63 | 1 << 16 | 1 << 17, keys)
    assert raw["optional"] == [6, 8, 10]
    assert raw["b"] == [1, 0, 1, 0, 0, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 0]
    assert raw["a"] == [-1, 1, -1, -1, -1, 1]
    keys = (1 << 544) | (1 << 547)
    assert nx.snapshot(42, 63, keys)["b"][13:] == [1, 0, 0, 1]
    assert nx.normalized(2, -32768, -32768, 32767) == 1
    assert nx.normalized(5, 32767, -32768, 32767) < -.99
    with pytest.raises(ValueError):
        nx.normalized(0, 0, 1, 1)


def test_held_at_start_and_frames_from_before_centering_cannot_count():
    sim = Simulated()
    sim.session = pad.Session()
    sim.frames(("a",), steps=40)
    sim.frames(steps=20)
    sim.gesture(("b",))
    assert not sim.session.data["rows"]
    sim.frames(steps=30)
    sim.gesture(("a",))
    assert pad.counts(sim.session.data) == (1, 0, 25)


@pytest.mark.parametrize("nx_action,rk_action,reason", [
    (("a",), (), "主控无响应"), (("b",), ("a",), "串到 A"),
    (("a",), ("a", "b"), "串到 B"), (("rx-",), ("rx+",), "串到 右摇杆 ←"),
    (("ly-",), ("ry-",), "串到 右摇杆 ↓"), (("du",), ("dl",), "串到 十字键 ←"),
])
def test_wrong_or_missing_action_is_not_a_pass(nx_action, rk_action, reason):
    sim = Simulated()
    sim.gesture(nx_action, rk_action)
    data = pad.validate(sim.session.finish("stop"), VERSIONS)
    key = nx_action[0]
    assert pad.verdict(data) == "fail"
    assert pad.explanation(key, data["rows"][key]) == reason


def test_rk_stuck_key_coincident_chord_or_source_drop_cannot_pass():
    sim = Simulated()
    sim.frames(("x",))
    sim.frames((), ("x",), steps=32)
    row = sim.session.data["rows"]["x"]
    assert pad.explanation("x", row) == "主控未复位"
    assert row["nx_up"] and not row["rk_up"]
    sim.frames()
    sim.gesture(("x", "y"))
    assert pad.counts(sim.session.data)[0] == 0
    assert sim.session.data["rows"]["x"]["issue"] == "mixed"
    sim.frames(("x",))
    sim.frames((), None, steps=32)
    sim.frames()
    assert sim.session.data["rows"]["x"]["issue"] == "gap"
    sim.gesture(("x",))
    assert pad.counts(sim.session.data)[0] == 1
    sim.gesture(("x",), ())
    assert pad.counts(sim.session.data) == (0, 1, 25)


def test_unrelated_old_press_idle_rk_and_optional_trigger_are_not_proof():
    sim = Simulated([6, 7, 8, 9, 10])
    sim.frames((), ("a",), steps=20)
    sim.gesture(("a",))
    assert sim.session.data["rows"]["a"]["issue"] == "baseline"
    sim.frames(("lt-half",))
    sim.gesture(("lt", "ltb"), ("lt",))
    rows = sim.session.data["rows"]
    assert pad.status("lt", rows["lt"]) == "pass" and pad.status("ltb", rows["ltb"]) == "fail"
    sim.frames(("rt-half",), ())
    sim.gesture(("rt", "rtb"))
    assert pad.explanation("rt", rows["rt"]) == "半扣不一致"
    sim.gesture(("lt", "ltb"))
    assert pad.explanation("lt", rows["lt"]) == "请缓慢半扣"
    sim.frames((), None, steps=18)
    sim.frames(("rb",), None)
    sim.frames((), None, steps=35)
    assert rows["rb"]["rk"] is None and pad.status("rb", rows["rb"]) == "incomplete"


def test_no_capture_or_empty_topic_is_incomplete_until_real_changes():
    sim = Simulated()
    sim.session = pad.Session()
    sim.frames((), None, steps=30)
    sim.frames(("a",), None)
    sim.frames((), None, steps=35)
    data = pad.validate(sim.session.finish("timeout"), VERSIONS)
    assert data["frames"]["rk"] == 0
    assert data["rows"]["a"]["nx"] == 1 and data["rows"]["a"]["rk"] is None
    assert pad.verdict(data) == "incomplete"


def test_trigger_half_only_during_release_does_not_count_and_unequal_peak_fails():
    sim = Simulated()
    sim.frames(("rt",))
    sim.frames(("rt-half",))
    sim.frames()
    rows = sim.session.data["rows"]
    assert not rows["rt"]["mid"] and pad.explanation("rt", rows["rt"]) == "请缓慢半扣"
    sim.frames(("lx+",))
    for side in ("nx", "rk"):
        frame = sample(sim.now + .01, "lx+", optional=sim.optional if side == "nx" else None)
        frame["a"][0] = 1. if side == "nx" else .67
        sim.session.feed(side, frame, sim.now + .01)
    sim.frames()
    assert pad.status("lx+", rows["lx+"]) == "pass"  # already matched at .95
    for index in range(14):
        sim.now += .02
        for side in ("nx", "rk"):
            frame = sample(sim.now, "lx+", optional=sim.optional if side == "nx" else None)
            frame["a"][0] = .65 if index < 4 or side == "rk" else 1.
            sim.session.feed(side, frame, sim.now)
    sim.frames()
    assert rows["lx+"]["paired"] and pad.explanation("lx+", rows["lx+"]) == "两端不一致"
    assert pad.status("lx+", rows["lx+"]) == "fail"


def test_identity_change_ends_run_and_incomplete_retest_isolated_from_history(store):
    uid = records.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, passing_pad())
    sim = Simulated()
    sim.gesture(("b",))
    sim.optional = []
    sim.frames()
    assert sim.session.data["end"] == "changed"
    records.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, sim.session.data)
    snap = records.current(store, SN)
    latest = snap["checks"]["gamepad"]
    assert latest["capture_id"] != uid and latest["result"] == "incomplete"
    assert set(latest["gamepad"]["rows"]) == {"b"}
    assert pad.verdict(snap["history"][1]["gamepad"]) == "pass"


def test_cannot_manually_pass_or_relabel_old_manual_mapping(store):
    uid = records.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    records._append(store, SN, ROBOT, CYCLE, dict(capture_id=uid, changes={"gamepad": "pass"}, note="legacy"))
    snap = records.current(store, SN)
    assert snap["checks"]["gamepad"]["result"] == "incomplete"
    assert "旧版" in snap["checks"]["gamepad"]["note"]
    assert any(r[3] == "通过" for r in records.details(snap))
    with pytest.raises(ValueError, match="手动"):
        records.save_results(store, SN, ROBOT, CYCLE, uid, {"gamepad": "pass"})


@pytest.mark.parametrize("change", [
    lambda d: d["rows"].pop("rs"), lambda d: d["rows"]["a"].update(rk=None),
    lambda d: d["rows"]["lt"].update(mid=False), lambda d: d.update(result="pass"),
    lambda d: d.update(optional=[8, 8]), lambda d: d["frames"].update(rk=0),
    lambda d: d["rows"]["lx-"].update(nx=1), lambda d: d["rows"]["lt"].update(rk=float("nan")),
    lambda d: d["rows"]["a"].update(nx_up=1), lambda d: d["rows"]["lb"].update(wrong="unexpected"),
])
def test_inconsistent_proof_rejected_at_save_and_import(store, change):
    data = passing_pad()
    change(data)
    with pytest.raises(ValueError):
        records.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, data)
    raw = dict(id="9b9b9b9b-1212-4123-8123-012345678901", robot_id=ROBOT,
               observed_at="2026-12-30T02:03:04Z", payload=json.dumps(dict(boards=VERSIONS, gamepad=data, station="fixture")))
    with pytest.raises(ValueError):
        records._parse(raw)


def test_reject_layout_drift_wrong_model_and_wrong_bridge():
    for update in (dict(b=[0] * 16), dict(a=[1.] * 7), dict(b=[2] * 17),
                   dict(a=[float("nan")] * 6), dict(optional=[]), dict(a=[True] * 6)):
        with pytest.raises(ValueError):
            pad.check_sample("rk", {**sample(2), **update})
    boards = deepcopy(VERSIONS)
    boards["main"]["versions"]["roboparty-rp-server"] = "0.0.0"
    with pytest.raises(ValueError):
        pad.validate(passing_pad(), boards)
