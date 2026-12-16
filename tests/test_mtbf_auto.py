"""Temporary observer, in-memory platform and durable workstation. No hardware."""
from contextlib import closing
from copy import deepcopy

import pytest
from test_mtbf_sync import (
    CONTEXT,
    PLAN,
    ROBOT,
    SEGMENT,
    Observer,
    Platform,
    Robot,
    Session,
    run_events,
)

from rp1_monitor import mtbf_auto, mtbf_events, mtbf_identity, mtbf_sync
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService

SITE = "https://test.invalid"
SN = "RP1-25"
AUTO = {"automatic": True, "robot": CONTEXT, "sn": SN, "auto_site": SITE}
START = {**AUTO, "action": "WALK_UNLOADED"}
TARGET = {"code": "RP1-MTBF-V1.1", "name": "整机 MTBF V1.1", "hours": 480,
          "task_hours": mtbf_events.PLAN_TASK_HOURS}


class Research(Platform):
    """Keep the POST bytes untouched as the backend receives them."""
    def __init__(self):
        super().__init__(PLAN)
        self.plans[0].update(serial_number=SN, test_plan=TARGET, plan_hours=480,
                             plan_task_hours=TARGET["task_hours"])
        self.offline = False
        self.lost_ack = False

    def call(self, method, path, payload=None, key=None):
        if self.offline:
            raise NativePlatformError("network_error")
        if method == "POST":
            self.calls.append((method, path, key))
            known = {event["event_id"] for _, event in self.rows}
            sent = payload["events"]
            for event in sent:
                mtbf_events.validate(event)
                assert event["plan_code"] in (PLAN, mtbf_auto.sn_code(SN))
                assert event["sn"] == SN and event["source_kind"] == "ros2"
            self.add(sent)
            if self.lost_ack:
                raise NativePlatformError("network_error")
            return {"accepted": [e["event_id"] for e in sent if e["event_id"] not in known],
                    "duplicates": [e["event_id"] for e in sent if e["event_id"] in known], "rejected": []}
        return super().call(method, path, payload, key)


@pytest.fixture
def device(tmp_path, monkeypatch):
    robot = Robot(tmp_path / "robot")
    observer = Observer(robot)
    monkeypatch.setattr(mtbf_sync, "station_journal", robot.exchange)
    monkeypatch.setattr(mtbf_sync, "station_runs", observer.runs)
    monkeypatch.setattr(mtbf_identity, "_read_registration", lambda context: (SN, "collector"))
    return observer


def desktop(path, server=None, *, system="RD", writer=True, site=SITE):
    service = NativePlatformService(path / "state", factory_directory=path / "factory")
    if server is not None:
        service.client = Session(server, system=system, writer=writer)
        service.client.base_url = site
    return service


def record(service, observer):
    view = service.operation("mtbf_start", START)["mtbf"]
    observer.checkpoint(300)
    run = view["current"]
    return service.operation("mtbf_end", {**AUTO, "segment_id": run["segment_id"], "plan_code": run["plan_code"]})["mtbf"]


def test_two_actions_same_plan_no_new_sample(tmp_path, device):
    server = Research()
    with closing(desktop(tmp_path, server)) as service:
        view = service.operation("mtbf_sync", {**AUTO, "sn": ""})["mtbf"]
        assert view["identity"]["sn"] == SN and view["plan_code"] == PLAN
        assert view["test_plan"] == {**TARGET, "provisional": False}
        assert sum(a["plan_hours"] for a in view["progress"]["actions"]) == 480
        view = record(service, device)
        assert view["auto_pending"] == 0 and view["latest"]["operator"] == "测试人员"
        current = service.operation("mtbf_start", {**START, "action": "DYNAMIC_FAST"})["mtbf"]["current"]
        assert current["action"] == "DYNAMIC_FAST" and current["plan_code"] == PLAN
        assert len(server.rows) == 4 and len({e["segment_id"] for _, e in server.rows}) == 2
        assert all(e["sn"] == SN for _, e in server.rows)


def test_local_then_reconnect_without_robot_restart_lost_ack(tmp_path, device):
    server = Research()
    with closing(desktop(tmp_path)) as service:
        view = record(service, device)
        assert view["auto_pending"] == 3 and view["test_plan"]["provisional"]
        assert view["latest"]["plan_code"] == mtbf_auto.sn_code(SN)
        assert service.operation("mtbf_view")["mtbf"]["local_sn_labels"] == {mtbf_auto.sn_code(SN): SN}
        with closing(service._records_store()) as store:
            original = mtbf_sync.local_events(store)
            mtbf_sync.save_events(store, run_events(SEGMENT, end="normal", sn=SN), on_robot=True)
    server.lost_ack = True
    with closing(desktop(tmp_path, server)) as service:
        assert service.operation("mtbf_flush")["auto_pending"] == 3
        assert [event for _, event in server.rows] == original
    server.lost_ack = False
    with closing(desktop(tmp_path, server)) as service:
        assert service.operation("mtbf_flush")["auto_pending"] == 0
        view = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert view["plan_code"] == PLAN and view["total"] == 2
        assert view["unsent"] == 4 and len(server.rows) == 3
        assert not view["test_plan"]["provisional"]


@pytest.mark.parametrize("blocked", ["duplicate", "unbound", "readonly", "wrong_case", "offline"])
def test_no_guessing_and_no_upload_without_unique_editable_match(tmp_path, device, blocked):
    server = Research()
    if blocked == "duplicate":
        server.plans.append({**server.plans[0], "plan_code": "M2"})
    elif blocked == "unbound":
        server.plans[0]["serial_number"] = None
    elif blocked == "readonly":
        server.plans[0]["editable"] = False
    elif blocked == "wrong_case":
        server.plans[0]["serial_number"] = SN.lower()
    else:
        server.offline = True
    with closing(desktop(tmp_path, server)) as service:
        original = deepcopy(server.plans)
        service.operation("mtbf_sync", AUTO)
        view = record(service, device)
        assert view["auto_pending"] == 3
        assert not server.rows and server.plans == original
        server.offline = False
        server.plans = Research().plans
        assert service.operation("mtbf_flush")["auto_pending"] == 0
        assert len(server.rows) == 3


def test_changed_registration_cannot_start_or_end_wrong_robot(tmp_path, device, monkeypatch):
    with closing(desktop(tmp_path)) as service:
        with pytest.raises(NativePlatformError, match="mtbf_sn_mismatch"):
            service.operation("mtbf_start", {**START, "sn": "OTHER"})
        view = service.operation("mtbf_start", START)["mtbf"]
        monkeypatch.setattr(mtbf_identity, "_read_registration", lambda context: ("OTHER", "collector"))
        conflict = service.operation("mtbf_sync", AUTO)["mtbf"]["identity"]
        assert conflict["conflict"] and not conflict["sn"]
        with pytest.raises(NativePlatformError, match="mtbf_sn_mismatch"):
            service.operation("mtbf_end", {**AUTO, "segment_id": view["current"]["segment_id"],
                                           "plan_code": view["plan_code"]})
        assert device.active


def test_no_transfer_to_other_site_user_or_channel(tmp_path, device):
    server = Research()
    server.offline = True
    with closing(desktop(tmp_path, server)) as service:
        assert record(service, device)["auto_pending"] == 3
    server.offline = False
    for kwargs in ({"system": "MFG"}, {"writer": False}):
        with closing(desktop(tmp_path, server, **kwargs)) as service, pytest.raises(NativePlatformError):
            service.operation("mtbf_flush")
    with closing(desktop(tmp_path, server, site="https://elsewhere.invalid")) as service:
        assert service.operation("mtbf_flush")["auto_pending"] == 0
    with closing(desktop(tmp_path, server)) as service:
        other = service.client.session()
        other["user"]["id"] = "another"
        service.client.session = lambda: other
        assert service.operation("mtbf_flush")["auto_pending"] == 0
    assert not server.calls
    with closing(desktop(tmp_path, server)) as service:
        assert service.operation("mtbf_flush")["auto_pending"] == 0
        assert len(server.rows) == 3


def test_never_restore_different_sn_to_same_robot_id(tmp_path, device):
    server = Research()
    with closing(desktop(tmp_path, server)) as service:
        with closing(service._records_store()) as store:
            mtbf_sync.ensure(store)
            mtbf_sync.save_events(store, run_events(SEGMENT, end="normal", robot_id=ROBOT, sn="previous"))
        view = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert view["total"] == 0
        assert "append" not in device.robot.calls


def test_offline_start_gets_plan_during_run_and_ends_under_original_hash(tmp_path, device):
    server = Research()
    with closing(desktop(tmp_path)) as service:
        original = service.operation("mtbf_start", START)["mtbf"]
        first = original["current"]
    with closing(desktop(tmp_path, server)) as service:
        device.checkpoint(600)
        live = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert live["plan_code"] == first["plan_code"] == mtbf_auto.sn_code(SN)
        assert live["identity"]["matched_code"] == PLAN and not live["test_plan"]["provisional"]
        end = service.operation("mtbf_end", {**AUTO, "segment_id": first["segment_id"],
                                             "plan_code": first["plan_code"]})["mtbf"]
        assert not end["current"] and not device.active
        refreshed = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert refreshed["total"] == 1 and refreshed["plan_code"] == PLAN
        assert refreshed["progress"]["hours_total"] == pytest.approx(1 / 6)
        assert len(server.rows) == 3 and all(e["plan_code"] == first["plan_code"] for _, e in server.rows)


def test_separate_rd_validation_sample_never_receives_480_hour_target(tmp_path, device):
    server = Research()
    server.plans[0].update(test_plan=None, plan_hours=None, plan_task_hours={})
    with closing(desktop(tmp_path, server)) as service:
        view = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert view["test_plan"] is None and view["progress"]["plan_hours"] is None
        assert all(a["plan_hours"] is None for a in view["progress"]["actions"])
