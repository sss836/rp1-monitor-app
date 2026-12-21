"""Qt UI with a controlled background transport. No station, credentials or network."""
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")
from test_desktop_platform import app  # noqa: F401
from test_mtbf_sync import CONTEXT, PLAN, ROBOT, SEGMENT, identity, run_events

from rp1_monitor import mtbf_auto, mtbf_events, mtbf_result
from rp1_monitor.desktop_mtbf import MtbfPanel


@pytest.fixture
def ui(app):  # noqa: F811
    harness = SimpleNamespace(robot=None, calls=[])

    def request(operation, payload, done):
        harness.calls.append((operation, payload, done))
        return True

    panel = harness.panel = MtbfPanel(request, lambda: harness.robot, lambda: True)
    panel.timer.stop()
    panel.resize(1140, 720)
    panel.show()
    app.processEvents()
    harness.robot = dict(CONTEXT)
    panel.tick()
    panel._next_sync = 0
    panel.tick()
    yield harness
    panel.close()
    panel.deleteLater()


def response(sn="SN-1", *, plans=(), running=False, conflict=False, reason="", pending=0):
    code = mtbf_result.DAILY
    match = {"robot_id": ROBOT, "sn": sn, "conflict": conflict, "reason": reason,
             "plan_code": code, "matched_code": code, "plan_label": "日常测试"}
    current = None
    if running:
        current = {**identity(SEGMENT, plan_code=code), "state": "running", "state_label": "运行中",
                   "duration_seconds": 30, "scene": "", "action": "DANCE"}
    return {"mtbf": {"robot_id": ROBOT, "identity": match, "plan_code": code, "plans": plans,
                     "connected": True, "online": True, "can_upload": True, "unsent": pending,
                     "auto_pending": pending, "progress": mtbf_events.progress([]), "segments": [],
                     "current": current}}


def test_auto_discovery_and_one_click_recording(ui):
    panel = ui.panel
    assert panel.action.isVisible() and not panel.plan.isVisible() and not panel.sn.isVisible()
    assert len(ui.calls) == 1
    operation, payload, complete = ui.calls[-1]
    assert operation == "mtbf_sync" and payload["automatic"] and not payload["plan_code"]
    complete(response())
    assert "SN-1" in panel.connection.text() and "日常测试" in panel.connection.text()
    panel.action.setCurrentIndex(panel.action.findData("DANCE"))
    panel.start_button.click()
    operation, payload, complete = ui.calls[-1]
    assert operation == "mtbf_start" and payload["automatic"] and payload["action"] == "DANCE"
    assert payload["sn"] == "SN-1" and payload["recording_mode"] == "daily" and not payload["plan_code"]
    value = response(running=True)
    complete(value)
    assert not panel.start_button.isEnabled() and panel.end_button.isEnabled()
    assert "AUTO-SN-" not in panel.current.text() + panel.plan.currentText() + panel.connection.text()
    assert "日常记录" in panel.status.text()
    panel.hide()
    panel._next_sync = 0
    panel.tick()
    assert ui.calls[-1][0] == "mtbf_sync" and ui.calls[-1][1]["automatic"]
    ui.calls[-1][2](value)
    panel.show()
    panel.end_button.click()
    operation, payload, complete = ui.calls[-1]
    assert operation == "mtbf_end" and payload["automatic"] and payload["reason"] == "normal"
    assert payload["segment_id"] == SEGMENT and payload["sn"] == "SN-1"
    complete(response())
    assert not panel.end_button.isEnabled() and panel.start_button.isEnabled()


def test_reconnection_drops_identity_and_late_callbacks(ui):
    panel = ui.panel
    old_callback = ui.calls[-1][2]
    plans = [{"plan_code": PLAN, "serial_number": "SN-1", "editable": True}]
    old_callback(response(plans=plans))
    assert PLAN not in panel.connection.text() and "日常测试" in panel.connection.text()
    assert not panel.selected_plan() and not panel.plan.isVisible()
    panel.mode.setCurrentIndex(1)
    assert not panel.selected_plan() and panel.plan.isEnabled()
    assert not panel.start_button.isEnabled()
    panel.plan.setCurrentIndex(0)
    assert panel.selected_plan() == PLAN
    ui.robot = None
    panel.tick()
    assert not panel.sn.text() and not panel.selected_plan()
    ui.robot = dict(CONTEXT)
    panel.tick()
    old_callback(response(plans=plans))
    assert not panel.sn.text() and not panel.selected_plan()
    panel._next_sync = 0
    panel.tick()
    assert not ui.calls[-1][1]["sn"] and not ui.calls[-1][1]["plan_code"]
    ui.calls[-1][2](response("", plans=plans, conflict=True, reason="实机 SN 冲突"))
    assert "实机 SN 冲突" in panel.connection.text() and not panel.selected_plan()
    assert not panel.start_button.isEnabled() and not panel.plan.isEnabled() and not panel.start()
    panel.reset_account()
    assert not panel.selected_plan() and not panel.sn.text()


def test_missing_identity_does_not_reuse_a_previous_sample(ui):
    panel = ui.panel
    plans = [{"plan_code": PLAN, "serial_number": "SN-1", "editable": True}]
    ui.calls[-1][2](response(plans=plans))
    assert not panel.selected_plan()
    panel.mode.setCurrentIndex(1)
    panel.plan.setCurrentIndex(0)
    assert panel.selected_plan() == PLAN
    panel.sync()
    ui.calls[-1][2](response("", plans=plans, reason="没有实机登记"))
    assert "没有实机登记" in panel.connection.text()
    assert not panel.selected_plan() and not panel.sn.text() and not panel.start()
    panel.more.click()
    assert panel.plan.isVisible() and panel.plan.isEnabled()
    before = len(ui.calls)
    panel.plan.setEditText("OLD-01")
    panel._next_sync = 0
    panel.tick()
    assert len(ui.calls) == before and panel.selected_plan() == "OLD-01"


def test_combined_history_reads_details_by_original_key(ui):
    panel = ui.panel
    plans = [{"plan_code": PLAN, "serial_number": "SN-1", "editable": True}]
    value = response(plans=plans)
    offline = mtbf_auto.sn_code("SN-1")
    value["mtbf"]["segments"] = mtbf_events.project(run_events(SEGMENT, plan_code=offline, end="normal"))
    ui.calls[-1][2](value)
    panel.segments.selectRow(0)
    assert panel.details() and ui.calls[-1][1]["plan_code"] == offline
    assert panel._page(20)
    action, payload, _ = ui.calls[-1]
    assert action == "mtbf_view" and payload["automatic"] and payload["sn"] == "SN-1" and payload["offset"] == 20


def test_paging_does_not_renew_or_hide_active_run(ui):
    panel = ui.panel
    ui.calls[-1][2](response(running=True))
    receipt = panel._last_receipt
    panel._next_sync = 123456789000
    assert panel._page(20)
    next_page = response()
    next_page["mtbf"].update(connected=False, offset=20, total=21)
    ui.calls[-1][2](next_page)
    assert panel.view["offset"] == 20 and panel.end_button.isEnabled()
    assert panel._last_receipt == receipt and panel._next_sync == 123456789000


@pytest.mark.parametrize("provisional", [False, True])
def test_shared_plan_highlights_chosen_action_without_restricting_actions(ui, provisional):
    panel = ui.panel
    value = response()
    value["mtbf"]["test_plan"] = {"code": "RP1-MTBF-V1.1", "name": "整机 MTBF V1.1",
                                  "hours": 480, "task_hours": mtbf_events.PLAN_TASK_HOURS,
                                  "provisional": provisional}
    ui.calls[-1][2](value)
    assert "整机 MTBF V1.1" in panel.progress_heading.text()
    assert ("参考方案" in panel.progress_heading.text()) == provisional
    for row, (code, target) in enumerate(mtbf_events.PLAN_TASK_HOURS.items()):
        panel.action.setCurrentIndex(panel.action.findData(code))
        assert panel.action_progress.isVisible()
        assert f"0.00 / {target} h" in panel.action_progress.text()
        assert panel.progress.item(row, 0).font().bold() and panel.start_button.isEnabled()
        assert not panel.progress.item((row + 1) % len(mtbf_events.ACTIONS), 0).font().bold()


def test_unregistered_legacy_run_requires_matching_manual_identity(ui):
    panel = ui.panel
    value = response("", running=True, reason="未登记 SN")
    value["mtbf"]["current"].update(plan_code=PLAN, sn="SN-1")
    ui.calls[-1][2](value)
    assert not panel.end_button.isEnabled() and "更多设置" in panel.connection.text()
    panel.more.click()
    panel.plan.setEditText(PLAN)
    panel.sn.setText("wrong")
    assert not panel.finish("normal")
    panel.sn.setText("SN-1")
    panel.tick()
    assert panel.end_button.isEnabled()
    panel.end_button.click()
    operation, payload, _ = ui.calls[-1]
    assert operation == "mtbf_end" and payload["sn"] == "SN-1" and not payload.get("automatic")
