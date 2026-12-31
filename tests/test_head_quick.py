"""Simulated SYS-016 quick checks. No hardware or publisher."""
import csv
from copy import deepcopy

import pytest
from gamepad_fixtures import Simulated, passing_pad, quick_pad
from test_interactive_head import CYCLE, ROBOT, SN, VERSIONS
from test_interactive_head import store as store

from rp1_monitor import head_gamepad as pad
from rp1_monitor import interactive_head as records


@pytest.mark.parametrize("stick", [("lx-",), ("ly+",), ("lx+",), ("ly-",), ("lx+", "ly-")])
@pytest.mark.parametrize("reverse", [True, False])
def test_either_order_any_direction_requires_two_separate_releases(stick, reverse):
    sim = Simulated(quick=True)
    first, second = (stick, ("a",)) if reverse else (("a",), stick)
    sim.gesture(first, reverse=reverse)
    assert pad.counts(sim.session.data) == (1, 0, 2)
    sim.frames(second, reverse=reverse)
    assert not sim.session.data["end"]
    assert pad.verdict(sim.session.data) == "incomplete"
    sim.frames(reverse=reverse)
    data = pad.validate(sim.session.data, VERSIONS)
    assert data["end"] == "complete" and pad.verdict(data) == "pass"
    assert len(data["rows"]) == 2 and "a" in data["rows"]
    assert list(pad.lines(data))[-1][2:] == ("已复位",) * 3


def test_no_passthrough_when_held_repeated_misc_or_wrong_inputs():
    sim = Simulated(quick=True)
    sim.session = pad.Session(quick=True)
    sim.frames(("a",), steps=40)
    sim.frames(steps=35)
    for key in ["b", "ls", "lt", "rx+", "du"]:
        sim.gesture((key,))
    assert sim.session.data["rows"] == {}
    sim.gesture(("a", "lx+"))
    assert pad.counts(sim.session.data) == (0, 0, 2)
    sim.gesture(("lx+",))
    sim.gesture(("ly-",), ("ly+",))
    assert pad.counts(sim.session.data) == (0, 1, 2)
    assert pad.verdict(sim.session.data) == "fail" and "lx+" not in sim.session.data["rows"]
    sim.gesture(("lx-", "ly+"), ("lx-", "ly-"))
    assert pad.verdict(sim.session.data) == "fail"
    sim.gesture(("lx-",))
    sim.gesture(("a",))
    assert pad.verdict(sim.session.data) == "pass" and sim.session.data["end"] == "complete"


def test_two_decisive_actions_end_automatically_even_when_mapping_fails():
    sim = Simulated(quick=True)
    sim.gesture(("a",), ("b",))
    assert not sim.session.data["end"]
    sim.gesture(("ly+",))
    data = pad.validate(sim.session.data, VERSIONS)
    assert data["end"] == "failed" and pad.verdict(data) == "fail"
    snapshot = deepcopy(data)
    sim.gesture(("a",))
    assert sim.session.data == snapshot
    with pytest.raises(ValueError):
        pad.validate(dict(quick_pad(), end="failed"), VERSIONS)


@pytest.mark.parametrize("problem", ["stuck", "stale", "missing", "wrong", "interrupted", "idle"])
def test_quick_check_does_not_pass_on_one_sided_or_stale_evidence(problem):
    sim = Simulated(quick=True)
    sim.gesture(("a",))
    if problem in ("missing", "idle"):
        sim.frames((), None, steps=25)
        sim.frames(("ly-",), None if problem == "missing" else ())
        sim.frames((), None if problem == "missing" else (), steps=32)
    elif problem == "stale":
        sim.frames(("ly-",))
        sim.frames((), None, steps=25)
        sim.frames()
    elif problem == "stuck":
        sim.frames(("ly-",))
        sim.frames((), ("ly-",), steps=35)
        assert list(pad.lines(sim.session.data))[-1][-1] == "主控未复位"
    elif problem == "wrong":
        sim.gesture(("ly-",), ("ry-",))
    else:
        sim.frames(("ly-",))
    data = pad.validate(sim.session.finish("timeout"), VERSIONS)
    assert data["end"] != "complete" and pad.verdict(data) != "pass"


def test_no_quick_full_or_completeness_relabel_and_legacy_compatible():
    full, quick = passing_pad(), quick_pad()
    assert not pad.is_quick(full) and "mode" not in full
    assert len(list(pad.lines(pad.validate(full, VERSIONS)))) == 27
    for invalid in [dict(full, mode="quick"), dict(quick, mode="fast"), dict(quick, rows={"a": quick["rows"]["a"]}),
                    dict(quick, rows={**quick["rows"], "lx+": full["rows"]["lx+"]}),
                    {k: v for k, v in quick.items() if k != "mode"}]:
        with pytest.raises(ValueError):
            pad.validate(invalid, VERSIONS)
    for field in ("rk_up", "nx_up", "paired"):
        fake = deepcopy(quick)
        fake["rows"]["ly+"][field] = False
        with pytest.raises(ValueError):
            pad.validate(fake, VERSIONS)


def test_latest_retest_and_mode_scoped_report_csv_and_saved_dialog(store, tmp_path):
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.desktop_head_gamepad import GamepadDialog

    app = QApplication.instance() or QApplication([])
    records.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, passing_pad())
    full = records.current(store, SN)["checks"]["gamepad"]
    records.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, quick_pad(wrong=True))
    snap = records.current(store, SN)
    current = snap["checks"]["gamepad"]
    assert current["result"] == "fail" and "快检" in current["note"]
    assert len(snap["history"]) == 2
    page = store.export_test_report(SN, tmp_path).read_text()
    assert "手柄穿透快检明细" in page and "串到 B" in page and "松开复位" in page
    assert "axes[5]" not in page and "扳机核对" not in page and "手柄映射明细" not in page
    with records.export_csv(snap, tmp_path).open(encoding="utf-8-sig") as stream:
        items = list(csv.DictReader(stream))
    assert [r["实测结果"] for r in items if r["项目"] == "手柄穿透快检"] == ["不通过"]
    assert [r["实测结果"] for r in items if r["项目"] == "手柄映射"] == ["通过"]
    for row, size in [(full, 27), (current, 3)]:
        dialog = GamepadDialog(None, SN, ROBOT, saved=row)
        assert not dialog.running and len(dialog.cells) == size
        assert ("快检" in dialog.windowTitle()) == (size == 3)
        dialog.close()
        dialog.deleteLater()
    app.processEvents()
