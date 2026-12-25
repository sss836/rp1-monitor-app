"""Offline tests, synthetic journal events and the actual observer wheel. No devices."""

import io
import json
import zipfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_desktop_platform import app  # noqa: F401
from test_mtbf_all_stations import SignedIn
from test_mtbf_auto import AUTO, Research, device  # noqa: F401
from test_mtbf_sync import OTHER, PLAN, ROBOT, SEGMENT, identity, run_events

from rp1_monitor import mtbf_events, mtbf_result, mtbf_sync
from rp1_monitor.desktop_mtbf import MtbfPanel
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService


@pytest.fixture
def desktop(app, tmp_path, device):  # noqa: F811
    with closing(NativePlatformService(tmp_path / "state", factory_directory=tmp_path / "factory")) as service:
        research = Research()
        service.client = SignedIn(research, "RD")
        requests = []

        def request(op, data, done):
            requests.append((op, data))
            done(service.operation(op, data))
            return True

        panel = MtbfPanel(request, lambda: AUTO["robot"], lambda: True)
        panel.timer.stop()
        panel.resize(1170, 730)
        panel.show()
        panel.sync()
        yield panel, service, research, requests
        panel.close()
        panel.deleteLater()


def choose(panel):
    panel.mode.setCurrentIndex(1)
    assert panel.selected_plan() == "" and not panel.start_button.isEnabled()
    panel.plan.setCurrentIndex(panel.plan.findData(PLAN))
    assert panel.selected_plan() == PLAN and panel.start()


def test_daily_never_associated_even_with_matching_sn(desktop, device):  # noqa: F811
    panel, service, research, _ = desktop
    assert panel.mode.currentData() == "daily" and not panel.selected_plan()
    assert panel.start()
    assert device.active["plan_code"] == mtbf_result.DAILY
    device.checkpoint(123)
    panel.finish("interrupted")
    assert panel.result_dialog is None and not research.calls and not panel.view["unsent"]
    assert panel.view["progress"]["hours_total"] == pytest.approx(123 / 3600)
    choose(panel)
    assert not panel.view["progress"]["hours_total"]
    assert len(panel.view["segments"]) == 1
    with closing(service._records_store()) as store:
        mtbf_sync.sync_backend(store, service.client)
    assert all(row["plan_code"] == PLAN for _, row in research.rows)


@pytest.mark.parametrize("problem", [True, False])
def test_end_before_questions_and_immutable_receipt(desktop, device, problem):  # noqa: F811
    panel, service, research, sent = desktop
    choose(panel)
    device.checkpoint(73)
    for message in ("alarm one", "alarm two"):
        device.write("fault", {"source": "rosout", "level": 40, "message": message})
    panel.sync()
    assert panel.result_dialog is None and device.active
    panel.interrupt_button.click()
    dialog = panel.result_dialog
    assert not device.active and dialog and dialog.fields.isHidden()
    assert panel.view["progress"]["hours_total"] == pytest.approx(73 / 3600)
    assert panel.view["summary"]["issues"] == 0
    dialog.save.click()
    assert dialog.message.text() and sent[-1][0] == "mtbf_end"
    dialog.issue.button(1).click()
    assert not dialog.fields.isHidden()
    dialog.cause.setCurrentText("硬件")
    dialog.phenomenon.setPlainText("模拟异常")
    dialog.log.setPlainText("synthetic log\nsecond line")
    dialog.save.click()
    assert "维修" in dialog.message.text()
    dialog.repair.button(1).click()
    if not problem:
        dialog.issue.button(0).click()
        assert dialog.fields.isHidden()
    dialog.save.click()
    assert panel.result_dialog is None
    assert panel.view["summary"]["issues"] == int(problem)
    op, request = sent[-1]
    assert op == "mtbf_result"
    saved = service.operation(op, request)["answer"]
    assert saved["has_issue"] is problem
    if problem:
        assert saved["repair"] and saved["cause"] == "硬件" and saved["log"].endswith("second line")
    else:
        assert set(saved) == {"has_issue", "end_event", "saved_at"}
        assert request["answer"] == {"has_issue": False}
    with pytest.raises(NativePlatformError):
        service.operation(op, {**request, "sn": "DIFFERENT"})
    with pytest.raises(NativePlatformError):
        service.operation(op, {**request, "answer": {"has_issue": True, "cause": "软件",
                                                    "phenomenon": "replacement", "repair": False}})
    panel.sync()
    row = panel.view["segments"][0]
    assert row["has_issue"] is problem and row["duration_seconds"] == 73
    assert panel.view["summary"]["issues"] == panel.view["summary"]["repairs"] == int(problem)
    data = service.operation("mtbf_details", {"plan_code": PLAN, "segment_id": row["segment_id"]})["details"]
    assert len(data["faults"]) == 2 and data["answer"] == saved
    assert all("synthetic log" not in json.dumps(e) for _, e in research.rows)


def test_switch_and_pause_never_reuse_ended_uuid(desktop, device):  # noqa: F811
    panel, service, _, sent = desktop
    choose(panel)
    original = device.active["segment_id"]
    device.checkpoint(6)
    panel.action.setCurrentIndex(panel.action.findData("DANCE"))
    panel.action.activated.emit(panel.action.currentIndex())
    assert device.active["action"] == "DANCE" and device.active["segment_id"] != original
    assert panel.result_dialog is None
    assert panel.view["summary"]["issues"] == 0
    op, request = sent[-1]
    assert request["switch_from"] == original
    with pytest.raises(NativePlatformError):
        service.operation(op, request)
    panel.pause_button.click()
    assert not device.active and not panel.result_dialog and panel.start_button.text() == "继续记录"
    panel.start_button.click()
    assert device.active["action"] == "DANCE" and len(panel.view["segments"]) == 3
    assert len({s["segment_id"] for s in panel.view["segments"]}) == 3
    assert panel.view["progress"]["hours_total"] == pytest.approx(6 / 3600)


def test_observed_end_prompts_once_and_can_be_completed_later(desktop, device):  # noqa: F811
    panel, _, _, _ = desktop
    choose(panel)
    device.checkpoint(10)
    panel._run_request("mtbf_sync", watch=True)
    assert not panel.result_dialog
    device.runs(AUTO["robot"], {"op": "end", "segment_id": device.active["segment_id"], "reason": "interrupted"})
    panel._run_request("mtbf_sync", watch=True)
    assert panel.result_dialog
    panel.result_dialog.reject()
    panel.sync()
    assert not panel.result_dialog
    panel.segments.selectRow(0)
    panel.report_button.click()
    assert panel.result_dialog
    panel.result_dialog.reject()


def test_daily_midnight_overlap_and_no_reporting_unknown_or_simulation(tmp_path):
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = mtbf_events.project(run_events(SEGMENT, end="interrupted") + run_events(OTHER, end="normal"))
    rows[0]["started_at"] = (midnight - timedelta(minutes=4)).isoformat()
    rows[1]["started_at"] = (midnight - timedelta(minutes=2)).isoformat()
    assert mtbf_events.progress(rows)["hours_total"] == pytest.approx(12 / 60)
    with closing(NativePlatformService(tmp_path / "state", factory_directory=tmp_path / "factory")) as service:
        with closing(service._records_store()) as store:
            mtbf_sync.ensure(store)
            summary = mtbf_result.summary(store, rows, rows, midnight + timedelta(hours=1))
            assert summary["today"]["WALK_UNLOADED"] == 8 * 60
    for change in (dict(source_kind="simulated"), dict(ended_at=None), dict(state="lost"),
                   dict(plan_code=mtbf_result.DAILY), dict(issues=["conflict"]), dict(state="observer_restarted")):
        assert not mtbf_result.can_report({**rows[0], **change})


def test_packaged_recorder_pause_is_time_bounded_and_read_only(tmp_path, monkeypatch):
    bundle = Path(__file__).parents[1] / "src/rp1_monitor/data/collector-bundle.zip"
    with zipfile.ZipFile(bundle) as archive:
        [name] = [p for p in archive.namelist() if "rp1_monitor_robot-" in p]
        with zipfile.ZipFile(io.BytesIO(archive.read(name))) as wheel:
            wheel.extractall(tmp_path / "observer")
    monkeypatch.syspath_prepend(str(tmp_path / "observer"))
    from rp1_robot import mtbf_runs
    from rp1_robot.mtbf_journal import MtbfJournal

    journal = MtbfJournal(tmp_path / "journal", ROBOT)
    with closing(mtbf_runs.MtbfRunRecorder(tmp_path / "recording", ROBOT, "ros2", lambda: {}, journal,
                                          reserve_bytes=0)) as recorder:
        recorder.begin(identity(str(uuid4())))
        assert recorder.list()["pause_detection"]
        start = recorder._started_monotonic
        now = [start + 30]
        monkeypatch.setattr(mtbf_runs, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: 2e9))
        pause = {"source": "rosout", "node": "test.inference_node", "message": "Inference paused", "level": 20}
        for override in ({"source": "incident"}, {"node": "different"}, {"message": "Inference paused?"},
                         {"source_at": {"sec": 1234, "nanosec": 0}}, {"message": "fell", "level": 40}):
            recorder.record_event({**pause, **override})
            assert recorder.active and recorder._pause is None
        recorder.record_event(pause)
        now[0] += 0.25
        recorder.record_event({**pause, "message": "Inference started"})
        assert recorder.active and recorder._pause is None
        now[0] = start + 45
        recorder.record_event(pause)
        now[0] += 1.1
        recorder.capture()
        assert not recorder.active
        [row] = mtbf_events.project(journal.read())
        assert row["state"] == "interrupted" and row["end_fault"] == "inference_paused"
        assert row["duration_seconds"] == 45 and not row["issues"]
        assert row["raw"]["bytes"] > 0


def test_close_before_deferred_sync_does_not_reopen_service(desktop, app):  # noqa: F811
    panel, service, _, requests = desktop
    panel._flow_saved()
    assert panel._sync_after_save.isActive()
    before = len(requests)
    panel.close()
    service.close()
    app.processEvents()
    assert not panel._sync_after_save.isActive()
    assert len(requests) == before
