"""Synthetic MTBF events, offscreen Qt and temporary private files only."""
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from test_mtbf_sync import CONTEXT, OTHER, PLAN, ROBOT, SEGMENT, Observer, Platform, Robot, Session, identity, key, run_events

from rp1_monitor import collector_runtime, mtbf_events as core, mtbf_sync as sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_workspace import NativePlatformService
from rp1_monitor.relay import RelayRuntime


def _hour(identifier, sn, stamp, *, missing=0.0):
    begin = datetime.fromisoformat(stamp)
    fields = identity(identifier, sn=sn)
    return [core.make_event(kind="started", sequence=0, at=stamp, elapsed_seconds=0, data={}, **fields),
            core.make_event(kind="ended", sequence=1, at=(begin+timedelta(hours=1)).isoformat(),
                            elapsed_seconds=3600, data={"reason": "normal", "fault": "", "raw": None,
                            "key": {**key(1), "missing_ratio": missing}}, **fields)]


def test_time_identity_conflicts_and_refreshable_cache(tmp_path, monkeypatch):
    with closing(FactoryStore(tmp_path)) as store:
        sync.ensure(store)
        sync.remember_plans(store, [{"plan_code": PLAN, "serial_number": "A"}])
        mine = _hour(SEGMENT, "A", "2026-01-01T08:00:00+08:00", missing=.999)
        mine += _hour(OTHER, "A", "2026-01-01T02:00:00+00:00")
        extra = _hour(str(uuid4()), "B", "2026-01-01T03:00:00+00:00")
        extra += _hour(str(uuid4()), "", "2026-01-01T04:00:00+00:00")
        sync.save_events(store, mine + extra)
        view = sync.view(store, plan_code=PLAN)
        assert view["progress"]["hours_total"] == 2.0 and view["total"] == 4
        assert view["latest"]["segment_id"] == OTHER
        assert any("样品身份" in w for w in view["warnings"])
        assert any("缺失率" in w for w in view["warnings"])
        spy = Mock(wraps=core.project)
        monkeypatch.setattr(core, "project", spy)
        assert sync.view(store, plan_code=PLAN)["progress"]["hours_total"] == 2
        spy.assert_not_called()
        conflict = {**mine[1], "elapsed_seconds": 1.0}
        conflict.update(event_id=core.compute_id(conflict))
        sync.save_events(store, [conflict])
        view = sync.view(store, plan_code=PLAN)
        assert len(sync.local_events(store)) == 9
        assert view["progress"]["hours_total"] == 1 and spy.call_count == 1
        assert any("冲突" in w for w in view["warnings"])
        assert sync.details(store, SEGMENT, PLAN, ROBOT)["segment"]["issues"]


def test_cache_preserves_freshness_and_does_not_trust_future_clock(tmp_path):
    now = datetime.now(timezone.utc)
    with closing(FactoryStore(tmp_path)) as store:
        sync.ensure(store)
        run = _hour(SEGMENT, "A", now.isoformat())
        sync.save_events(store, run[:1])
        assert sync.view(store, robot_id=ROBOT, now=now)["current"]["state"] == "running"
        assert sync.view(store, robot_id=ROBOT, now=now+timedelta(minutes=16))["current"]["state"] == "lost"
        skew = sync.view(store, robot_id=ROBOT, now=now-timedelta(hours=48))
        assert skew["current"]["state"] == "lost" and skew["current"]["clock_skew"]


def test_restart_reuses_intent_and_end_revalidates_target(tmp_path):
    observer = Observer(Robot(tmp_path / "home"))
    calls = []

    def drop_reply(context, request):
        calls.append(request)
        result = observer.runs(context, request)
        if request["op"] == "start":
            raise sync.MtbfSyncError("offline", "synthetic")
        return result

    with closing(FactoryStore(tmp_path / "records")) as store:
        sync.ensure(store)
        with pytest.raises(sync.MtbfSyncError, match="synthetic"):
            sync.start(CONTEXT, plan_code=PLAN, action="DANCE", sn="A", runs=drop_reply, store=store)
    with closing(FactoryStore(tmp_path / "records")) as store:
        sync.ensure(store)
        run = sync.start(CONTEXT, plan_code=PLAN, action="DANCE", sn="A", runs=drop_reply, store=store)
        assert sum(r["op"] == "start" for r in calls) == 1
        for code, sn in ((PLAN, "B"), ("OTHER", "A")):
            with pytest.raises(sync.MtbfSyncError):
                sync.end(CONTEXT, run["segment_id"], plan_code=code, sn=sn, runs=drop_reply)
        assert not any(r["op"] == "end" for r in calls)
        assert sync.end(CONTEXT, run["segment_id"], plan_code=PLAN, sn="A", runs=drop_reply)["state"] == "sealed"


def test_disconnected_resend_only_frozen_sealed_selection(tmp_path):
    platform = Platform(PLAN)
    service = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "records")
    service.client = Session(platform)
    sn = "SN-" + PLAN
    with closing(service._records_store()) as store:
        sync.ensure(store)
        for segment in (SEGMENT, OTHER, str(uuid4())):
            sync.save_events(store, run_events(segment, end="normal", sn=sn))
        sync.save_events(store, run_events(str(uuid4()), end="normal", sn=sn, robot_id="SECOND"))
        sync.save_events(store, run_events(str(uuid4()), end="normal", sn=sn, plan_code="OTHER"))
        sync.save_events(store, run_events(str(uuid4()), sn=sn))
    try:
        view = service.operation("mtbf_sync", {"plan_code": PLAN})["mtbf"]
        assert not platform.rows and any(p["reason"] for p in view["pending_runs"])
        chosen = {row["segment_id"]: row["digest"] for row in view["pending_runs"]
                  if row["segment_id"] in (SEGMENT, OTHER)}
        body = {"plan_code": PLAN, "robot_id": ROBOT, "sn": sn, "segments": chosen}
        platform.plans[0]["editable"] = False
        refused = service.operation("mtbf_resend", body)
        assert refused["platform"]["state"] == "error" and not platform.rows
        platform.plans[0]["editable"] = True
        invalid = service.operation("mtbf_resend", {**body, "segments": {SEGMENT: "modified"}})
        assert invalid["platform"]["state"] == "error" and not platform.rows
        sent = service.operation("mtbf_resend", body)
        assert sent["platform"]["pushed"] == 8 and sent["mtbf"]["unsent"] > 0
        assert {row["segment_id"] for _, row in platform.rows} == {SEGMENT, OTHER}
        assert service.operation("mtbf_resend", body)["platform"]["pushed"] == 0
        service.client = Session(platform, writer=False)
        from rp1_monitor.platform_client import NativePlatformError
        with pytest.raises(NativePlatformError):
            service.operation("mtbf_resend", body)
    finally:
        service.client = None
        service.close()


def test_fault_history_is_not_truncated_and_copy_receipt_is_bound(tmp_path):
    start = run_events(SEGMENT, minutes=0)[0]
    identifier = str(uuid4())
    faults = [core.make_event(kind="fault", sequence=i, at=start["at"], elapsed_seconds=i,
        data={"level":40, "source":"incident", "message":"待核实 · " + identifier}, **identity(SEGMENT)) for i in range(1,29)]
    with closing(FactoryStore(tmp_path)) as store:
        sync.ensure(store)
        sync.save_events(store, [start, *faults])
        request = {"copy_kind":"incident", "length":15, "segment_id":identifier, "sha256":"a"*64}
        receipt = {"bytes":15, "path":"synthetic", "sha256":"a"*64}
        with pytest.raises(sync.MtbfSyncError):
            sync.remember_copy(store, ROBOT, request, {**receipt, "bytes":10})
        sync.remember_copy(store, ROBOT, request, receipt)
        details = sync.details(store, SEGMENT, PLAN, ROBOT)
        assert len(details["faults"]) == 28 and details["segment"]["marker_count"] == 28
        assert details["copies"][0][0] == identifier
        with pytest.raises(sync.MtbfSyncError):
            sync.details(store, SEGMENT, "WRONG", ROBOT)


def test_prefix_proof_is_recomputed_and_unchanged_pages_skip_validation():
    raw = b"".join(core.canonical(event) + b"\n" for event in run_events(SEGMENT, minutes=60))
    validate = Mock(wraps=core.validate)
    page = collector_runtime._mtbf_read_page(raw, ROBOT, validate, 0, 10, None)
    validate.reset_mock()
    tail = collector_runtime._mtbf_read_page(raw, ROBOT, validate, 10, 20, page["prefix"])
    assert validate.call_count == len(tail["events"]) == 3
    with pytest.raises(ValueError, match="损坏"):
        collector_runtime._mtbf_read_page(raw.replace(b"SN-1", b"SN-3", 1), ROBOT, validate, 10, 20, page["prefix"])


@pytest.mark.parametrize("stage", ["receive", "upload"])
def test_relay_sqlite_failure_preserves_worker_and_retries(tmp_path, stage):
    relay = object.__new__(RelayRuntime)
    relay._tls_verify = True
    relay.stop_event = Mock()
    relay.stop_event.is_set.side_effect = [False,False,True]
    relay._log_failure = Mock()
    relay._lock = Mock()
    relay.worker_success = {}
    relay.storage_failures = {}
    relay.last_error = relay.receiver_error = ""
    worker = Mock(side_effect=[sqlite3.OperationalError("synthetic"),None])
    setattr(relay, stage+"_once", worker)
    getattr(relay, stage)()
    assert relay._log_failure.call_count == 1 and worker.call_count == 2
    assert relay.stop_event.wait.call_count == 2


def test_offscreen_identity_guard_and_marker_lane(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from rp1_monitor.desktop_mtbf import MtbfPanel
    from test_desktop_platform import wait_for
    from rp1_monitor.desktop_platform import PlatformMonitorWindow
    from rp1_monitor.station_config import StationConfig
    from test_desktop_platform import MockPlatform

    app = QApplication.instance() or QApplication([])
    service = MockPlatform()
    window = PlatformMonitorWindow("http://127.0.0.1:1", platform_service=service, factory_directory=tmp_path/"factory",
                                  station_config=StationConfig(workstation_type="RD", status="file"))
    monkeypatch.setattr(window, "connect_source", lambda: None)
    monkeypatch.setattr(window, "restore_station_connection", lambda *a: None)
    monkeypatch.setattr(window, "_mtbf_robot", lambda: CONTEXT)
    panel = window.mtbf_panel
    assert isinstance(panel, MtbfPanel)
    window.open_mtbf()
    wait_for(app, lambda: window.platform_worker is None)
    assert service.calls[-1][0] == "mtbf_view"
    panel._robot = lambda: CONTEXT
    panel._set_mode("mtbf")
    panel._fill_plans([{"display_name":"x"*65,"plan_code":PLAN}])
    assert panel.selected_plan() == PLAN
    run = {**identity(SEGMENT, plan_code="OTHER"), "state":"running", "duration_seconds":1}
    panel.view = {"current":run,"robot_id":ROBOT,"connected":True}
    panel._live = (SEGMENT,0,time.monotonic())
    panel.sn.setText("SN-1")
    panel._last_receipt = time.monotonic()
    assert panel._current() is None
    run["plan_code"] = PLAN
    assert panel._current() is run
    panel._last_receipt -= 100
    assert panel._current() is None
    panel.set_available(False)
    station = Mock(return_value={"incident_id":str(uuid4()),"at_ns":time.time_ns()})
    monkeypatch.setattr(sync, "station_runs", station)
    assert panel.mark_button.isEnabled() and panel.mark()
    assert not panel.mark()
    wait_for(app, lambda: window._marker_worker is None)
    assert station.call_count == 1 and "设备接受" in panel.mark_receipt.text()
    assert [action for action, _ in service.calls] == ["mtbf_view"]
    window.close()
    window.deleteLater()
