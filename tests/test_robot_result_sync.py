"""Two isolated workstations and a fake robot result endpoint; no hardware access."""

import csv
import hashlib
import io
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from rp1_monitor.factory_client import SEGMENTS_PATH, FactoryClient
from rp1_monitor.factory_models import FactorySegmentInfo
from rp1_monitor.factory_result_summary import build_result_csv
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.robot_result_sync import _rank, is_pending, recover_motion_segments, synchronize


class Robot:
    def __init__(self, sn="SAMPLE-28", robot="ROBOT-A"):
        self.sn = sn
        self.robot = robot
        self.records = {}
        self.writes = []
        self.online = True

    def exchange(self, context, *, sn=None, entries=()):
        if not self.online:
            raise ValueError("disconnected")
        assert context["robot_id"] == self.robot
        if entries:
            assert sn == self.sn
            self.writes.append(entries)
        for row in entries:
            key = row["row_key"]
            if key not in self.records or _rank(row) > _rank(self.records[key]):
                self.records[key] = row
        return {"sn": self.sn, "robot_id": self.robot, "entries": list(self.records.values())}

    def sync(self, store):
        return synchronize(store, {"robot_id": self.robot}, exchange=self.exchange)


class HistoryRelay:
    url = "http://127.0.0.1:19191"

    def __init__(self, robot, directory, monkeypatch):
        self.robot = robot
        self.directory = directory
        self.segments, self.manifests, self.databases, self.calls = [], {}, {}, []
        self.active = None
        transport = httpx.MockTransport(self.respond)
        monkeypatch.setattr(FactoryClient, "_client", lambda _: httpx.Client(transport=transport))

    def add(self, kind, *, state="sealed", sn=None):
        identifier = str(uuid4())
        info = FactorySegmentInfo(
            segment_id=identifier, sn=sn or self.robot.sn, robot_id=self.robot.robot,
            source_kind="ros2", test_type=kind, state=state, started_at="2026-12-01T00:00:00Z",
            ended_at="2026-12-01T00:10:00Z" if state != "recording" else None,
        ).model_dump(mode="json")
        self.segments.append(info)
        path = self.directory / (identifier + ".sqlite")
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value BLOB);
                CREATE TABLE samples(group_name TEXT,sequence INTEGER,observed_at TEXT,elapsed_seconds REAL,payload BLOB);
                CREATE TABLE events(sequence INTEGER,observed_at TEXT,payload BLOB);
            """)
            db.executemany("INSERT INTO metadata VALUES (?,?)", [
                ("schema_version", json.dumps(info["schema_version"])), ("segment", json.dumps(info)),
            ])
        raw = path.read_bytes()
        self.manifests[identifier] = dict(info, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        self.databases[identifier] = raw
        return identifier

    def respond(self, request):
        assert request.method == "GET"
        path = request.url.path
        self.calls.append(path)
        if path == "/api/v1/state":
            return httpx.Response(200, json={"robot_id": self.robot.robot, "source_kind": "ros2"})
        if path == SEGMENTS_PATH:
            return httpx.Response(200, json={"segments": self.segments, "active_segment_id": self.active})
        _, _, identifier, action = path.rsplit("/", 3)
        if action == "manifest":
            return httpx.Response(200, json=self.manifests[identifier])
        assert action == "data"
        return httpx.Response(200, content=self.databases[identifier])


@pytest.mark.parametrize("dof", [24, 28])
def test_recover_motion_imports_verified_ended_segments_once(tmp_path, monkeypatch, dof):
    robot = Robot()
    relay = HistoryRelay(robot, tmp_path, monkeypatch)
    kinds = ("standing", "walking", "running", "stunt")
    expected = tuple(relay.add(kind) for kind in kinds)
    if dof == 28:
        expected = expected[:-1]
    relay.active = relay.add("walking", state="recording")
    relay.add("standing", sn="OTHER-SAMPLE")
    with closing(FactoryStore(tmp_path / "store")) as store:
        robot.sync(store)
        store.set_model_dof(robot.sn, dof)
        assert recover_motion_segments(store, robot.sn, relay.url, robot.robot) == expected
        assert {row["segment_id"] for row in store.list_segments(robot.sn)} == set(expected)
        assert not store.list_segments("OTHER-SAMPLE")
        assert {call for call in relay.calls if call.endswith("/data")} == {
            f"{SEGMENTS_PATH}/{identifier}/data" for identifier in expected
        }
        relay.calls.clear()
        assert recover_motion_segments(store, robot.sn, relay.url, robot.robot) == ()
        assert relay.calls == ["/api/v1/state", SEGMENTS_PATH]
        with pytest.raises(ValueError, match="尚未绑定当前实机"):
            recover_motion_segments(store, robot.sn, relay.url, "OTHER-ROBOT")
        assert relay.calls == ["/api/v1/state", SEGMENTS_PATH]


def test_recover_motion_keeps_good_segment_when_another_manifest_changes(tmp_path, monkeypatch):
    robot = Robot()
    relay = HistoryRelay(robot, tmp_path, monkeypatch)
    wrong = relay.add("standing")
    relay.manifests[wrong]["sn"] = "OTHER-SAMPLE"
    good = relay.add("stunt", state="interrupted")
    with closing(FactoryStore(tmp_path / "store")) as store:
        robot.sync(store)
        with pytest.raises(ValueError, match="取回了 1 段.*清单与已核对的历史片段不一致"):
            recover_motion_segments(store, robot.sn, relay.url, robot.robot)
        assert [row["segment_id"] for row in store.list_segments(robot.sn)] == [good]
        assert f"{SEGMENTS_PATH}/{wrong}/data" not in relay.calls


def test_manual_completion_accepts_synced_functional_observations(tmp_path):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "first")) as first, closing(FactoryStore(tmp_path / "second")) as second:
        robot.sync(first)
        first.save_functional_check(robot.sn, "battery_hot_swap", "pass")
        robot.sync(first)
        robot.sync(second)
        second.save_functional_check(robot.sn, "remote_estop", "pass")
        result = second.set_completed(robot.sn, 4, True)
        assert result["completed"] and result["status"] == "incomplete"
        assert "7200" in result["completion_note"]
        assert second.results(robot.sn)[3]["functional_checks"]["battery_hot_swap"]["latest"]["conclusion_source"] == "robot_summary"
        assert "时长证据待复核" in build_result_csv(second, robot.sn).decode("utf-8-sig")
        second.save_functional_check(robot.sn, "battery_hot_swap", "incomplete")
        assert not second.results(robot.sn)[3]["completed"]


def test_switch_pc_preserves_manual_and_automatic_results_and_reports(tmp_path):
    robot = Robot()
    first = FactoryStore(tmp_path / "first")
    first.set_model_dof(robot.sn, 28)
    first.save_report_edits("", [], station_id="PC-FIRST")
    robot.sync(first)
    first.save_light_observation(robot.sn, False)
    first.save_estop_pairing(robot.sn, "pass")
    report = dict(id="RP002", robot_id=robot.robot, source_kind="ros2", report_id=str(uuid4()),
                  created_at="2026-10-01T02:03:04+00:00", result="pass", message="test",
                  details={}, tui_version="fixture")
    first.save_board_snapshot(robot.sn, robot.robot, "ros2", {"RP002": report})
    robot.sync(first)
    assert set(robot.records) == {"SYS-001", "SYS-001/RP002", "SYS-002", "SYS-012"}
    assert robot.records["SYS-001/RP002"]["observed_at"] == report["created_at"]
    assert not robot.records["SYS-002"]["row"].get("evidence")
    other_dir = tmp_path / "second"
    second = FactoryStore(other_dir)
    second.save_report_edits("", [], station_id="PC-SECOND")
    robot.sync(second)
    assert second.model_dof(robot.sn) == 28
    assert second.sn_identity(robot.sn) == {"robot_id": robot.robot, "source_kind": "ros2"}
    assert len(robot.writes) == 1
    second.close()
    second = FactoryStore(other_dir)
    rows = {r["row_key"]: r for r in second.report_rows(robot.sn)}
    assert rows["SYS-002"]["verdict"] == "不通过" and "机器人" in rows["SYS-002"]["robot_summary"]
    assert rows["SYS-001/RP002"]["actual_result"] == robot.records["SYS-001/RP002"]["row"]["actual_result"]
    csv_rows = list(csv.reader(io.StringIO(build_result_csv(second, robot.sn).decode("utf-8-sig"))))
    assert any("不通过" in r and "机器人" in r[-1] for r in csv_rows)
    from rp1_monitor.factory_trace_upload import read_trace, select_project_rows
    from rp1_monitor.local_records import LocalRecordIndex
    from rp1_monitor.upload_ledger import UploadLedger

    archive = Path(second.export_result_summary(robot.sn, tmp_path / "exports"))
    from rp1_monitor.factory_preview import preview_result_csv

    assert preview_result_csv(archive)["source_id"] == "PC-SECOND"
    assert "原记录工位 PC-FIRST" in rows["SYS-002"]["robot_summary"]
    exported = archive.read_bytes()
    read_trace(archive, exported)
    selected = list(csv.reader(io.StringIO(select_project_rows(exported, ["SYS-002"]).decode("utf-8-sig"))))
    assert len(selected) == 2 and selected[1][7] == "SYS-002" and selected[1][15] == "不通过"
    html = Path(second.export_test_report(robot.sn, tmp_path / "reports")).read_text()
    assert "SYS-001/RP002" in html and "保存的结果摘要" in html
    ledger = UploadLedger(other_dir)
    index = LocalRecordIndex(second, ledger)
    index.refresh()
    record, = index.list()
    assert record.failures == ["SYS-002"]
    assert record.first_tested_at == report["created_at"]
    assert record.last_tested_at == robot.records["SYS-012"]["observed_at"]
    assert ledger.latest()[0] == {}

    # A saved edit to a result read from the robot has its own actual decision time.
    second.save_report_edits(robot.sn, [dict(row_key="SYS-002", source_token=rows["SYS-002"]["source_token"],
        fields={"verdict": "通过", "notes": "现场再次确认"}, reason="复测")])
    robot.sync(second)
    assert robot.records["SYS-002"]["row"]["verdict"] == "通过"
    assert "现场再次确认" in robot.records["SYS-002"]["row"]["notes"]
    robot.sync(first)
    assert len(robot.writes) == 2
    assert next(r for r in first.report_rows(robot.sn) if r["row_key"] == "SYS-002")["verdict"] == "通过"
    first.close()
    second.close()


def test_retry_persisted_offline_results_only_for_paired_identity(tmp_path):
    folder = tmp_path / "factory"
    store, robot = FactoryStore(folder), Robot()
    robot.sync(store)
    robot.online = False
    store.save_functional_check(robot.sn, "remote_estop", "fail", "现场急停未通过")
    assert is_pending(store, robot.sn)
    with pytest.raises(ValueError, match="disconnected"):
        robot.sync(store)
    store.close()
    store = FactoryStore(folder)
    wrong = Robot(robot="ROBOT-B")
    with pytest.raises(ValueError, match="机器人"):
        wrong.sync(store)
    assert not wrong.writes
    other_sn = Robot(sn="OTHER")
    other_sn.sync(store)
    assert not other_sn.writes and is_pending(store, robot.sn)
    robot.online = True
    robot.sync(store)
    assert robot.records["SYS-007"]["row"]["verdict"] == "不通过"
    assert not is_pending(store, robot.sn)
    robot.sync(store)
    assert len(robot.writes) == 1
    store.close()


def test_trial_missing_sn_and_simulated_evidence_never_written(tmp_path):
    robot = Robot()
    free = FactoryStore(tmp_path / "free", free_test=True)
    with pytest.raises(ValueError, match="自由测试"):
        robot.sync(free)
    store = FactoryStore(tmp_path / "real")
    assert Robot(sn=None).sync(store)[0]["sn"] is None
    store.save_board_snapshot(robot.sn, robot.robot, "simulated", {})
    with pytest.raises(ValueError, match="来源"):
        robot.sync(store)
    assert not robot.writes
    manual = FactoryStore(tmp_path / "simulated-only-manual")
    manual.manual_preview = (robot.sn, "SIM-ROBOT", "simulated")
    manual.save_light_observation(robot.sn, True)
    assert next(r for r in manual.report_rows(robot.sn) if r["row_key"] == "SYS-002")["source_kind"] == "simulated"
    with pytest.raises(ValueError, match="来源"):
        robot.sync(manual)
    manual.close()
    free.close()
    store.close()


def test_native_window_auto_opens_serial_and_reconnects_without_platform(tmp_path, monkeypatch):
    import time

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("pyqtgraph")
    from PySide6.QtWidgets import QApplication

    from rp1_monitor import desktop_robot_results
    from rp1_monitor.desktop_factory import FactoryPanel

    robot = Robot()
    url = "http://127.0.0.1:12001"
    context = {"robot_id": robot.robot, "relay_url": url, "station_url": "http://127.0.0.1:12002",
               "station_token_file": tmp_path / "viewer", "connected": True, "generation": 1}
    monkeypatch.setattr(desktop_robot_results, "synchronize", lambda store, context: robot.sync(store))
    app = QApplication.instance() or QApplication([])

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert predicate()

    panel = FactoryPanel(lambda: url, tmp_path / "factory", lambda: dict(context))
    frame = {"robot_id": robot.robot, "source_kind": "ros2", "upload": {"collector_connected": True}}
    try:
        panel.set_frame(frame)
        panel.robot_results.poll()
        wait_for(lambda: panel.sn == robot.sn and panel.robot_results.worker is None)
        assert robot.sn in panel.current_sn.text()
        panel.mark_disconnected()
        panel.record_estop_pairing("fail")
        wait_for(lambda: not panel.busy)
        panel.robot_results.poll()
        assert "待同步" in panel.robot_results.status.text()
        panel.set_frame(frame)
        panel.robot_results.poll()
        wait_for(lambda: panel.robot_results.table.rowCount() == 1 and panel.robot_results.worker is None)
        assert panel.robot_results.table.item(0, 0).text() == "SYS-012"
        assert panel.robot_results.table.item(0, 2).text() == "不通过"
        panel.mark_disconnected()
        assert panel.robot_results.table.rowCount() == 0
    finally:
        wait_for(panel.shutdown)
        panel.close()
        app.processEvents()


def test_local_change_during_write_remains_pending(tmp_path):
    store, robot = FactoryStore(tmp_path), Robot()
    robot.sync(store)
    store.save_estop_pairing(robot.sn, "pass")

    def exchange(context, **request):
        answer = robot.exchange(context, **request)
        if request.get("entries"):
            store.save_estop_pairing(robot.sn, "fail")
        return answer

    synchronize(store, {"robot_id": robot.robot}, exchange=exchange)
    assert is_pending(store, robot.sn)
    robot.sync(store)
    assert robot.records["SYS-012"]["row"]["verdict"] == "不通过"
    assert not is_pending(store, robot.sn)
    store.close()


def test_auxiliary_subitems_fit_upload_template_and_retain_source(tmp_path):
    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_trace_upload import select_project_rows

    first, second = FactoryStore(tmp_path / "first"), FactoryStore(tmp_path / "second")
    robot = Robot()
    first.save_report_edits("", [], station_id="PC-A")
    second.save_report_edits("", [], station_id="PC-B")
    first.set_model_dof(robot.sn, 28)
    robot.sync(first)
    # A synthetic interrupted capture avoids claiming any motion or acceptance.
    capture = {"side":"left", "bus":"can0", "node":1, "started_at":"2026-09-09T08:00:00+00:00",
               "ended_at":"2026-09-09T08:00:01+00:00", "outcome":"cancelled", "fault_codes":[0]*6,
               "issue":"测试用例已取消", "baseline":False, "disabled":False, "position_frames":0,
               "status_frames":0, "samples":[]}
    first.save_dexhand(robot.sn, robot.robot, "ros2", capture)
    robot.sync(first)
    assert robot.records["SYS-013/left"]["row"]["verdict"] == "待复核"
    robot.sync(second)
    path = Path(second.export_result_summary(robot.sn, tmp_path / "reports"))
    assert preview_result_csv(path)["source_id"] == "PC-B"
    selected = select_project_rows(path.read_bytes(), ["SYS-013"]).decode("utf-8-sig")
    assert "SYS-013/left" in selected and capture["ended_at"] in selected
    assert len(list(csv.reader(io.StringIO(selected)))) == 2
    first.close()
    second.close()
