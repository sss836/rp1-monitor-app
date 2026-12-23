"""MTBF run records across the robot journal, two desktops and the platform; no hardware or network.

The robot side runs the real runtime code against a temporary home (and once through the packaged
SSH command); the platform is an in-memory stand-in with the shapes of ``/api/v1/mtbf-runs``.
"""

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import uuid
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from rp1_monitor import collector_runtime as remote
from rp1_monitor import mtbf_events as core
from rp1_monitor import mtbf_sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.mtbf_sync import MtbfSyncError

ROBOT = "RP1-ROBOT-01"
PLAN = "RP1.3-SYS-001"
SEGMENT = "0b6c3f4e-1a2b-4c3d-8e9f-001122334455"
OTHER = "1c7d4e5f-2b3c-4d4e-9f0a-112233445566"
CONTEXT = {"robot_id": ROBOT, "relay_url": "http://127.0.0.1:9305", "station_url": "http://127.0.0.1:18980",
           "station_token_file": "/nonexistent/viewer-token.txt"}


def key(observations=300):
    return {"motor_temperature_max": 50.0, "mos_temperature_max": 40.0, "battery_soc_min": 70.0,
            "battery_voltage_min": 47.0, "exception_count": 0, "missing_ratio": 0.0, "observations": observations}


def identity(segment, **changes):
    return {"segment_id": segment, "robot_id": ROBOT, "source_kind": "ros2", "sn": "SN-1", "plan_code": PLAN,
            "action": "WALK_UNLOADED", "scene": "室内平地", "operator": "op", "station": "PC-01", **changes}


def run_events(segment, *, minutes=10, end=None, **changes):
    """A started event, a checkpoint every 5 minutes and optionally the ended event."""
    start = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    fields = identity(segment, **changes)
    events = [core.make_event(kind="started", sequence=0, at=start.isoformat(), elapsed_seconds=0, data={},
                              **fields)]
    for number in range(1, minutes // 5 + 1):
        events.append(core.make_event(
            kind="checkpoint", sequence=number, at=(start + timedelta(minutes=5 * number)).isoformat(),
            elapsed_seconds=300 * number, data={"key": key(300 * number)}, **fields))
    if end:
        events.append(core.make_event(
            kind="ended", sequence=len(events), at=(start + timedelta(minutes=minutes)).isoformat(),
            elapsed_seconds=minutes * 60, data={"reason": end, "fault": "", "key": key(minutes * 60), "raw": None},
            **fields))
    return events


def ids(events):
    return [event["event_id"] for event in events]


class Robot:
    """The runtime ``mtbf-journal`` action on a temporary home, plus what the observer itself writes."""

    def __init__(self, home):
        home.mkdir(parents=True, exist_ok=True)
        self.home = home
        self.directory = home / remote._MTBF_DIRECTORY
        self.path = self.directory / core.journal_name(ROBOT)
        self.calls = []

    def exchange(self, context, body):
        assert context["robot_id"] == ROBOT
        self.calls.append(body["op"])
        return remote.main(dict(body, action="mtbf-journal", robot_id=context["robot_id"]), _home=self.home)

    def observe(self, *events):
        # The observer's journal writer: private directory and file, one canonical JSON line per event.
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as handle:
            handle.write(b"".join(core.canonical(event) + b"\n" for event in events))

    def lines(self):
        return [json.loads(line) for line in self.path.read_bytes().splitlines()]

    def reimage(self):
        shutil.rmtree(self.home / remote._LATEST_DIRECTORY)


class Observer:
    """The observer's ``/api/v1/mtbf/runs`` as the station relays it; it writes its own journal."""

    def __init__(self, robot):
        self.robot, self.active, self.elapsed, self.sequence = robot, None, 0.0, 0
        self.journal_error = ""

    def write(self, kind, data):
        event = core.make_event(kind=kind, sequence=self.sequence, at=datetime.now(timezone.utc).isoformat(),
                                elapsed_seconds=self.elapsed, data=data, **self.active)
        self.sequence += 1
        self.robot.observe(event)
        return event

    def checkpoint(self, seconds):
        self.elapsed = seconds
        return self.write("checkpoint", {"key": key(int(seconds))})

    def runs(self, context, body):
        assert context["robot_id"] == ROBOT
        if body["op"] == "start":
            if self.active:
                raise MtbfSyncError("mtbf_robot_unavailable", "已有运行段在记录（诊断编号 X）")
            self.active, self.elapsed, self.sequence = dict(body["run"]), 0.0, 0
            self.write("started", {})
            return {**self.active, "state": "recording", "ended_at": None}
        if body["op"] == "end":
            assert body["segment_id"] == self.active["segment_id"]
            self.write("ended", {"reason": body["reason"], "fault": "", "key": key(int(self.elapsed)), "raw": None})
            run, self.active = self.active, None
            return {**run, "state": "interrupted" if body["reason"] == "interrupted" else "sealed",
                    "ended_at": datetime.now(timezone.utc).isoformat()}
        return {"segments": [{**self.active, "state": "recording"}] if self.active else [],
                "active_segment_id": self.active["segment_id"] if self.active else None,
                "active_elapsed_seconds": self.elapsed if self.active else None,
                "journal_error": self.journal_error}


class Platform:
    """In-memory ``/api/v1/mtbf-runs``: sample plans, events by robot or sample, idempotent receive."""

    def __init__(self, *plans):
        self.plans = [{"asset_id": "asset-" + code, "plan_code": code, "display_name": "样品" + code,
                       "serial_number": "SN-" + code, "plan_hours": 100, "plan_task_hours": {"WALK_UNLOADED": 50},
                       "editable": True} for code in plans]
        self.rows, self.calls = [], []

    def add(self, events):
        known = set(ids(event for _, event in self.rows))
        for event in events:
            if event["event_id"] not in known:
                self.rows.append((len(self.rows) + 1, deepcopy(event)))
                known.add(event["event_id"])

    def call(self, method, path, payload=None, key=None):
        self.calls.append((method, path, key))
        url = urlsplit(path)
        assert url.path.startswith(mtbf_sync.BASE)
        route = url.path[len(mtbf_sync.BASE):]
        if (method, route) == ("GET", "/plans"):
            return {"items": deepcopy(self.plans), "schema": core.SCHEMA}
        if (method, route) == ("GET", "/events"):
            query = {name: values[0] for name, values in parse_qs(url.query).items()}
            assert {"robot_id", "plan_code"} & set(query), "the platform requires a filter"
            after, limit = int(query.get("after", 0)), int(query.get("limit", 1000))
            rows = [(seq, event) for seq, event in self.rows if seq > after
                    and all(event[name] == query[name] for name in ("robot_id", "plan_code") if name in query)]
            return {"items": [deepcopy(event) for _, event in rows[:limit]],
                    "next_after": rows[limit - 1][0] if len(rows) > limit else None}
        if (method, route) == ("POST", "/events"):
            assert key and key.startswith("mtbf-events-") and 1 <= len(payload["events"]) <= 256
            known = {event["event_id"] for _, event in self.rows}
            plans = {plan["plan_code"] for plan in self.plans}
            accepted, duplicates, rejected = [], [], []
            for event in payload["events"]:
                core.validate(event)
                if event["plan_code"] not in plans:
                    rejected.append({"event_id": event["event_id"], "code": "mtbf_plan_not_found", "message": "无"})
                elif event["event_id"] in known:
                    duplicates.append(event["event_id"])
                else:
                    self.add([event])
                    known.add(event["event_id"])
                    accepted.append(event["event_id"])
            return {"accepted": accepted, "duplicates": duplicates, "rejected": rejected}
        raise AssertionError(path)


class Session:
    """The signed-in platform client as ``NativePlatformService`` uses it for MTBF."""

    def __init__(self, platform, *, writer=True, system="RD"):
        self.platform, self.writer, self.system = platform, writer, system
        self.cancel_event, self.generation = None, 1

    def session(self):
        return {"authenticated": True, "system": self.system, "generation": 1,
                "user": {"id": "u1", "username": "person-a", "display_name": "测试人员", "role": "TEST_EXECUTOR",
                         "must_change_password": False},
                "can_submit_research": self.writer, "can_submit_factory": False, "can_review_factory": False}

    def call(self, method, path, payload=None, key=None):
        return self.platform.call(method, path, payload=payload, key=key)

    def clear(self):
        pass

    def cancel_current_request(self):
        pass


def install(home, robot_id):
    root = home / remote.MANAGED
    name = "f" * 32
    (root / "releases" / name).mkdir(parents=True, exist_ok=True)
    remote._write(root / remote.MARKER, {"product": remote.PRODUCT, "schema": 1, "robot_id": robot_id})
    remote._write(root / "installation.json", {"release": name, "version": "1", "robot_id": robot_id,
                                               "sample_sn": "SN-1"})


def test_robot_journal_pages_restores_union_and_stays_private(tmp_path):
    robot = Robot(tmp_path)
    assert robot.exchange(CONTEXT, {"op": "read"}) == {
        "robot_id": ROBOT, "journal": robot.path.name, "offset": 0, "exists": False, "total": 0, "events": []}
    assert not robot.directory.exists()
    events = run_events(SEGMENT, end="normal")
    robot.observe(*events[:2])
    # Power loss in the middle of the observer's next line.
    with robot.path.open("ab") as handle:
        handle.write(core.canonical(events[2])[:40])
    page = robot.exchange(CONTEXT, {"op": "read", "offset": 1, "limit": 1})
    assert page["total"] == 2 and page["events"] == events[1:2] and page["exists"]
    answer = robot.exchange(CONTEXT, {"op": "append", "events": events})
    assert answer["added"] == ids(events[2:]) and answer["confirmed"] == ids(events) and answer["total"] == 4
    assert robot.lines() == events
    assert robot.exchange(CONTEXT, {"op": "append", "events": events[::-1]})["added"] == []
    assert robot.lines() == events
    with pytest.raises(ValueError, match="编号与内容不符"):
        robot.exchange(CONTEXT, {"op": "append", "events": [{**events[1], "scene": "改过"}]})
    with pytest.raises(ValueError, match="不属于该机器人"):
        robot.exchange(CONTEXT, {"op": "append", "events": run_events(OTHER, robot_id="RP1-ROBOT-02")})
    for body, message in (({"op": "read", "limit": 2001}, "分页"), ({"op": "read", "offset": -1}, "分页"),
                          ({"op": "delete"}, "不支持"), ({"op": "append", "events": []}, "1到256")):
        with pytest.raises(ValueError, match=message):
            robot.exchange(CONTEXT, body)
    assert robot.lines() == events

    robot.reimage()
    assert robot.exchange(CONTEXT, {"op": "append", "events": events})["added"] == ids(events)
    assert stat.S_IMODE(robot.directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(robot.path.stat().st_mode) == 0o600
    robot.directory.chmod(0o755)
    with pytest.raises(ValueError, match="私有"):
        robot.exchange(CONTEXT, {"op": "read"})
    robot.directory.chmod(0o700)
    robot.observe(run_events(OTHER, robot_id="RP1-ROBOT-02")[0])
    with pytest.raises(ValueError, match="其他机器人"):
        robot.exchange(CONTEXT, {"op": "read"})
    install(tmp_path, "RP1-ROBOT-02")
    with pytest.raises(ValueError, match="不一致"):
        robot.exchange(CONTEXT, {"op": "read"})


def test_packaged_ssh_command_carries_the_event_rules(tmp_path):
    from rp1_monitor.collector_manager import RUNTIME_HELPERS, _runtime_command

    events = run_events(SEGMENT, end="interrupted")

    def over_ssh(body):
        # The actual packaged command with a clean HOME and no installed project.
        result = subprocess.run(shlex.split(_runtime_command(helpers=RUNTIME_HELPERS["mtbf-journal"])),
                                cwd=tmp_path, env={"PATH": os.defpath, "HOME": str(tmp_path)}, capture_output=True,
                                check=True, input=json.dumps(dict(body, action="mtbf-journal", robot_id=ROBOT)).encode())
        return json.loads(result.stdout)

    assert over_ssh({"op": "read"})["exists"] is False
    assert over_ssh({"op": "append", "events": events})["confirmed"] == ids(events)
    assert over_ssh({"op": "read", "offset": 0, "limit": 2000})["events"] == events
    refused = over_ssh({"op": "append", "events": [{**events[0], "scene": "改过"}]})
    assert refused["ok"] is False and "编号与内容不符" in refused["error"]


def test_two_desktops_union_through_the_robot_and_restore_after_reimage(tmp_path, monkeypatch):
    monkeypatch.setattr(mtbf_sync, "ROBOT_PAGE", 2)
    monkeypatch.setattr(mtbf_sync, "BATCH", 2)
    robot = Robot(tmp_path / "robot")
    first = run_events(SEGMENT, minutes=10)
    robot.observe(*first[:2])
    with closing(FactoryStore(tmp_path / "a")) as a, closing(FactoryStore(tmp_path / "b")) as b:
        state = mtbf_sync.sync_robot(a, CONTEXT, exchange=robot.exchange)
        assert (state["read"], state["restored"], state["journal_reset"]) == (2, 0, False)
        assert mtbf_sync.cursor(a, "robot", ROBOT) == (robot.path.name, 2, first[1]["event_id"])
        robot.observe(first[2])
        with robot.path.open("ab") as handle:
            handle.write(b'{"schema":"rp1.mtbf')
        state = mtbf_sync.sync_robot(a, CONTEXT, exchange=robot.exchange)
        assert (state["read"], state["restored"], state["journal_reset"]) == (1, 0, False)
        assert mtbf_sync.cursor(a, "robot", ROBOT)[1:] == (3, first[2]["event_id"])

        # Reimage: a new journal as long as the old position, holding only a new segment.
        robot.reimage()
        second = run_events(OTHER, minutes=15, action="DANCE")
        robot.observe(*second)
        state = mtbf_sync.sync_robot(a, CONTEXT, exchange=robot.exchange)
        assert (state["read"], state["restored"], state["journal_reset"]) == (4, 3, True)
        assert sorted(ids(robot.lines())) == sorted(ids(first + second))
        assert mtbf_sync.view(a, robot_id=ROBOT)["not_on_robot"] == 0

        state = mtbf_sync.sync_robot(b, CONTEXT, exchange=robot.exchange)
        assert (state["read"], state["restored"]) == (7, 0)
        assert sorted(ids(mtbf_sync.local_events(b))) == sorted(ids(first + second))

        # Same segment with another scene is refused on every desktop, never merged into it.
        forged = run_events(SEGMENT, minutes=5, scene="改过")[1]
        robot.observe(forged)
        state = mtbf_sync.sync_robot(a, CONTEXT, exchange=robot.exchange)
        assert state["read"] == 0 and state["conflict_count"] == 1
        assert forged["event_id"] not in ids(mtbf_sync.local_events(a))
        assert mtbf_sync.save_events(b, [forged])[1][0]["event_id"] == forged["event_id"]

        robot.reimage()
        refused = {"robot_id": ROBOT, "confirmed": []}
        with pytest.raises(MtbfSyncError) as error:
            mtbf_sync.sync_robot(a, CONTEXT, exchange=lambda context, body: robot.exchange(context, body)
                                 if body["op"] == "read" else refused)
        assert error.value.code == "mtbf_robot_unconfirmed"
        assert mtbf_sync.view(a, robot_id=ROBOT)["not_on_robot"] == 7
        assert mtbf_sync.sync_robot(a, CONTEXT, exchange=robot.exchange)["restored"] == 7
        assert sorted(ids(robot.lines())) == sorted(ids(first + second))


def test_single_26_hour_run_reconnects_and_round_trips_all_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setattr(mtbf_sync, "ROBOT_PAGE", 75)
    monkeypatch.setattr(mtbf_sync, "PLATFORM_PAGE", 80)
    robot, platform = Robot(tmp_path / "robot"), Platform(PLAN)
    events = run_events(SEGMENT, minutes=26 * 60 + 1, end="normal", sn="SN-" + PLAN)
    raw = {"bytes": (3 << 30) + 37, "sha256": "a" * 64}
    last = events[-1]
    events[-1] = core.make_event(**identity(SEGMENT, sn="SN-" + PLAN), kind="ended", sequence=last["sequence"],
                                 at=last["at"], elapsed_seconds=last["elapsed_seconds"], data=dict(last["data"], raw=raw))
    with closing(FactoryStore(tmp_path / "a")) as first, closing(FactoryStore(tmp_path / "b")) as second:
        robot.observe(*events[:121])
        assert mtbf_sync.sync_robot(first, CONTEXT, exchange=robot.exchange)["read"] == 121
        robot.observe(*events[121:])
        assert mtbf_sync.sync_robot(first, CONTEXT, exchange=robot.exchange)["read"] == len(events) - 121
        assert mtbf_sync.sync_robot(first, CONTEXT, exchange=robot.exchange)["read"] == 0
        assert mtbf_sync.sync_backend(first, platform, robot_ids=[ROBOT])["pushed"] == len(events)
        assert mtbf_sync.sync_backend(second, platform, robot_ids=[ROBOT], upload=False)["pulled"] == len(events)
        assert sorted(ids(mtbf_sync.local_events(second))) == sorted(ids(events))
        view = mtbf_sync.view(second, robot_id=ROBOT, plan_code=PLAN)
        assert view["latest"]["raw"] == raw
        assert view["latest"]["duration_seconds"] == 26 * 3600 + 60
        assert [p["seconds"] for p in view["checkpoint_series"][SEGMENT]] == [
            e["elapsed_seconds"] for e in events[1:]
        ]


def test_platform_pull_pages_upload_and_refusals(tmp_path, monkeypatch):
    monkeypatch.setattr(mtbf_sync, "PLATFORM_PAGE", 2)
    platform = Platform(PLAN)
    # This test measures overlap for a single bound sample. A mismatched SN is now isolated.
    mine = run_events(SEGMENT, minutes=10, end="normal", sn="SN-" + PLAN)
    theirs = run_events(OTHER, minutes=15, action="DANCE", sn="SN-" + PLAN)
    unknown = run_events(str(uuid.uuid4()), minutes=0, plan_code="NO-SUCH-PLAN")
    platform.add(theirs)
    with closing(FactoryStore(tmp_path)) as store:
        mtbf_sync.ensure(store)
        mtbf_sync.save_events(store, mine + unknown)
        state = mtbf_sync.sync_backend(store, platform, robot_ids=[ROBOT], plan_codes=[PLAN], upload=False)
        assert (state["pulled"], state["pushed"]) == (4, 0)
        assert not [call for call in platform.calls if call[0] == "POST"]
        assert mtbf_sync.cached_plans(store)[0]["plan_code"] == PLAN

        state = mtbf_sync.sync_backend(store, platform, robot_ids=[ROBOT], plan_codes=[PLAN])
        assert (state["pulled"], state["pushed"], state["rejected"]) == (0, 4, 1)
        assert state["rejected_items"][0]["code"] == "mtbf_plan_not_found"
        assert sorted(ids(event for _, event in platform.rows)) == sorted(ids(theirs + mine))
        view = mtbf_sync.view(store, robot_id=ROBOT, plan_code=PLAN)
        assert view["unsent"] == 1 and any("平台没有该计划样品" in item for item in view["warnings"])
        walk = view["progress"]["actions"][0]
        assert walk["plan_hours"] == 50
        assert view["progress"]["recorded_hours"] == pytest.approx(1500 / 3600)
        assert view["progress"]["overlap_hours"] == pytest.approx(600 / 3600)
        assert view["progress"]["hours_total"] == pytest.approx(900 / 3600)
        assert view["progress"]["plan_hours"] == 100 and view["plan"]["serial_number"] == "SN-" + PLAN

        # Only the refused event is sent again, under a key derived from the batch content.
        state = mtbf_sync.sync_backend(store, platform)
        assert (state["pushed"], state["rejected"]) == (0, 1)
        digest = hashlib.sha256(unknown[0]["event_id"].encode()).hexdigest()
        assert [call[2] for call in platform.calls if call[0] == "POST"][-1] == "mtbf-events-" + digest[:48]
        platform.plans.append({**platform.plans[0], "plan_code": "NO-SUCH-PLAN"})
        assert mtbf_sync.sync_backend(store, platform)["pushed"] == 1
        assert mtbf_sync.view(store, robot_id=ROBOT)["unsent"] == 0

        bad = Platform(PLAN)
        bad.call = lambda method, path, payload=None, key=None: (
            {"items": []} if path.endswith("/plans") else {"items": [], "next_after": 0})
        with pytest.raises(MtbfSyncError) as error:
            mtbf_sync.sync_backend(store, bad, robot_ids=[ROBOT])
        assert error.value.code == "mtbf_platform_invalid"


def test_service_runs_segments_offline_and_uploads_after_login(tmp_path, monkeypatch):
    from rp1_monitor.platform_client import NativePlatformError
    from rp1_monitor.platform_workspace import NativePlatformService

    robot = Robot(tmp_path / "robot")
    observer = Observer(robot)
    monkeypatch.setattr(mtbf_sync, "station_journal", robot.exchange)
    monkeypatch.setattr(mtbf_sync, "station_runs", observer.runs)
    service = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "factory")
    try:
        empty = service.operation("mtbf_view", {"robot": None, "plan_code": PLAN})["mtbf"]
        assert not empty["online"] and not empty["connected"] and empty["current"] is None
        assert empty["progress"]["hours_total"] == 0 and empty["progress"]["plan_hours"] == 480
        assert robot.calls == []
        with pytest.raises(NativePlatformError) as error:
            service.operation("mtbf_start", {"robot": None, "plan_code": PLAN, "action": "DANCE"})
        assert error.value.code == "mtbf_robot_required"
        with pytest.raises(NativePlatformError) as error:
            service.operation("mtbf_start", {"robot": CONTEXT, "plan_code": PLAN, "action": "WALK"})
        assert error.value.code == "mtbf_run_invalid" and "走路" in error.value.message
        with pytest.raises(NativePlatformError) as error:
            service.operation("mtbf_sync", {"robot": {**CONTEXT, "relay_url": ""}, "plan_code": PLAN})
        assert error.value.code == "mtbf_robot_required"

        started = service.operation("mtbf_start", {"robot": CONTEXT, "plan_code": PLAN, "action": "DANCE",
                                                    "scene": " 展厅 ", "operator": ""})
        run = started["run"]
        assert run["action"] == "DANCE" and run["scene"] == "展厅" and run["station"].startswith("desktop-")
        assert started["robot"]["state"] == "synced" and "platform" not in started
        view = started["mtbf"]
        assert view["connected"] and view["current"]["segment_id"] == run["segment_id"]
        assert view["current"]["state"] == "running" and view["unsent"] == 1 and not view["online"]
        with pytest.raises(NativePlatformError) as error:
            service.operation("mtbf_start", {"robot": CONTEXT, "plan_code": PLAN, "action": "DANCE"})
        assert "已有运行段在记录" in error.value.message

        observer.checkpoint(300.0)
        observer.elapsed = 312.5
        view = service.operation("mtbf_sync", {"robot": CONTEXT, "plan_code": PLAN})["mtbf"]
        assert view["current"]["duration_seconds"] == 312.5 and view["latest"]["key"] == key(300)
        observer.journal_error = "磁盘已满"
        view = service.operation("mtbf_sync", {"robot": CONTEXT, "plan_code": PLAN})["mtbf"]
        assert "机器人运行日志暂不可写：磁盘已满" in view["warnings"]
        observer.journal_error = ""

        # Disconnected: the desktop still shows the last known state of the robot's records.
        offline = service.operation("mtbf_view", {"robot": None, "plan_code": PLAN})["mtbf"]
        assert offline["current"] is None and offline["latest"]["segment_id"] == run["segment_id"]
        assert offline["progress"]["actions"][3]["hours"] == pytest.approx(300 / 3600)

        ended = service.operation("mtbf_end", {"robot": CONTEXT, "plan_code": PLAN,
                                                "segment_id": run["segment_id"], "reason": "interrupted"})
        assert ended["run"]["state"] == "interrupted"
        view = ended["mtbf"]
        assert view["current"] is None and view["latest"]["state_label"] == "人工中断"
        assert view["unsent"] == 3 and view["not_on_robot"] == 0

        platform = Platform(PLAN)
        service.client = Session(platform, writer=False)
        reader = service.operation("mtbf_sync", {"robot": CONTEXT, "plan_code": PLAN})
        assert reader["platform"]["pushed"] == 0 and reader["mtbf"]["online"] and not reader["mtbf"]["can_upload"]
        assert reader["mtbf"]["plans"][0]["plan_code"] == PLAN and not platform.rows
        service.client = Session(platform)
        online = service.operation("mtbf_sync", {"robot": CONTEXT, "plan_code": PLAN})
        assert online["platform"]["pushed"] == 3 and online["mtbf"]["unsent"] == 0 and online["mtbf"]["can_upload"]
        assert sorted(ids(event for _, event in platform.rows)) == sorted(ids(robot.lines()))
        service.client = Session(platform, system="MFG")
        assert not service.operation("mtbf_sync", {"robot": CONTEXT, "plan_code": PLAN})["mtbf"]["online"]
    finally:
        service.client = None
        service.close()


def test_station_routes_need_the_station_token_and_pass_robot_reasons(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from rp1_monitor.deploy_policy import station_headers
    from rp1_monitor.factory_client import FactoryClientError
    from rp1_monitor.station import create_station_app

    directory = tmp_path / "station"
    app = create_station_app(directory)
    api = TestClient(app, base_url="http://127.0.0.1:18980")
    context = {**CONTEXT, "station_token_file": str(directory / "viewer-token.txt")}
    seen = []

    def journal(query):
        seen.append(query.model_dump())
        return {"robot_id": query.robot_id, "journal": "journal.jsonl", "offset": query.offset, "exists": True,
                "total": 0, "events": []}

    def runs(query):
        seen.append(query.model_dump())
        if query.op == "start":
            raise FactoryClientError("已有运行段在记录", 409)
        if query.op == "end":
            raise RuntimeError("tunnel closed")
        return {"segments": [], "active_segment_id": None}

    monkeypatch.setattr(app.state.station, "mtbf_journal", journal)
    monkeypatch.setattr(app.state.station, "mtbf_runs", runs)
    monkeypatch.setattr(mtbf_sync.httpx, "Client", lambda **kwargs: api)
    assert mtbf_sync.station_journal(context, {"op": "read", "offset": 3, "limit": 2000})["offset"] == 3
    assert seen[-1]["relay_url"] == CONTEXT["relay_url"] and seen[-1]["limit"] == 2000
    assert mtbf_sync.station_runs(context, {"op": "list"}) == {"segments": [], "active_segment_id": None}
    with pytest.raises(MtbfSyncError, match="已有运行段在记录"):
        mtbf_sync.start(context, plan_code=PLAN, action="WALK_UNLOADED", scene="室内")
    assert seen[-1]["run"]["plan_code"] == PLAN and seen[-1]["run"]["source_kind"] == "ros2"
    with pytest.raises(MtbfSyncError, match="回执未确认"):
        mtbf_sync.end(context, SEGMENT, "interrupted")
    assert seen[-1]["segment_id"] == SEGMENT and seen[-1]["reason"] == "interrupted"
    with pytest.raises(MtbfSyncError, match="参数无效"):
        mtbf_sync.station_journal(context, {"op": "read", "offset": 0, "limit": 5000})
    headers = station_headers(context)
    for path in ("/api/v1/station/mtbf-journal", "/api/v1/station/mtbf-runs"):
        result = api.post(path, headers={"Authorization": headers["Authorization"]},
                          json={"robot_id": ROBOT, "relay_url": CONTEXT["relay_url"]})
        assert result.status_code == 403


def test_robot_client_checks_identity_and_passes_observer_reasons():
    from rp1_monitor.factory_client import FactoryClientError
    from rp1_monitor.mtbf_sync import RUNS_PATH, RobotMtbfClient

    state = {"robot_id": ROBOT, "active": None}

    def handler(request):
        path = request.url.path
        if path == "/api/v1/state":
            return httpx.Response(200, json={"robot_id": state["robot_id"], "source_kind": "ros2"})
        if path == RUNS_PATH and request.method == "GET":
            active = state["active"]
            return httpx.Response(200, json={"robot_id": ROBOT, "segments": [active] if active else [],
                                             "active_segment_id": active and active["segment_id"]})
        if path == RUNS_PATH:
            if state["active"]:
                return httpx.Response(409, json={"detail": "已有运行段在记录"})
            state["active"] = {**json.loads(request.content), "state": "recording", "ended_at": None}
            return httpx.Response(200, json=state["active"])
        if path.endswith("/end"):
            assert request.extensions["timeout"]["read"] == mtbf_sync.SEAL_TIMEOUT
            if not state["active"] or path.split("/")[-2] != state["active"]["segment_id"]:
                return httpx.Response(404, json={"detail": "not found"})
            run = {**state["active"], "state": "interrupted", "ended_at": "2026-12-11T12:00:00Z"}
            state["active"] = None
            return httpx.Response(200, json=run)
        return httpx.Response(404)

    client = RobotMtbfClient("http://127.0.0.1:18081", transport=httpx.MockTransport(handler))
    run = {**identity(SEGMENT), "plan_code": f" {PLAN} "}
    assert client.start(run)["plan_code"] == PLAN
    with pytest.raises(FactoryClientError, match="已有运行段在记录") as error:
        client.start({**run, "segment_id": OTHER})
    assert error.value.status_code == 409
    listing = client.runs()
    assert listing["active_segment_id"] == SEGMENT and listing["segments"][0]["action"] == "WALK_UNLOADED"
    with pytest.raises(FactoryClientError) as error:
        client.start({**run, "action": "WALK"})
    assert error.value.status_code == 422
    assert client.end(SEGMENT, "interrupted")["state"] == "interrupted"
    with pytest.raises(FactoryClientError, match="404|0.4.3"):
        client.end(OTHER)
    state["robot_id"] = "RP1-ROBOT-02"
    with pytest.raises(FactoryClientError, match="身份"):
        client.runs()

@pytest.mark.parametrize("kind", ["incident", "run"])
def test_native_save_requires_matching_robot_and_digest(tmp_path, kind):
    payload = b"simulated evidence"
    digest = hashlib.sha256(payload).hexdigest()
    identifier = str(uuid.uuid4())

    def handler(request):
        if request.url.path.endswith("/state"):
            return httpx.Response(200, json={"robot_id": ROBOT, "source_kind": "ros2"})
        assert request.url.path == f"/api/v1/mtbf/{kind}s/{identifier}/data"
        return httpx.Response(200, content=payload)

    client = mtbf_sync.RobotMtbfClient("http://127.0.0.1:18891", transport=httpx.MockTransport(handler))
    destination = tmp_path / "copies"
    with pytest.raises(ValueError, match="身份"):
        client.save_copy("wrong", identifier, kind, digest, len(payload), destination)
    with pytest.raises(ValueError, match="SHA256"):
        client.save_copy(ROBOT, identifier, kind, "a" * 64, len(payload), destination)
    assert not list(destination.iterdir())
    remote = client.save_copy(ROBOT, identifier, kind, digest, len(payload), destination)
    assert remote == client.save_copy(ROBOT, identifier, kind, digest, len(payload), destination)
    with pytest.raises(ValueError, match="原件长度"):
        client.save_copy(ROBOT, identifier, kind, digest, len(payload) + 1, destination)
    local, = destination.iterdir()
    assert local.read_bytes() == payload and not local.stat().st_mode & 0o077


def test_selected_scope_does_not_send_another_robot_or_sample(tmp_path):
    platform = Platform(PLAN)
    mine = run_events(SEGMENT, end="normal")
    with closing(FactoryStore(tmp_path)) as store:
        mtbf_sync.ensure(store)
        mtbf_sync.save_events(store, mine + run_events(OTHER, robot_id="OTHER")
                              + run_events(str(uuid.uuid4()), plan_code="NO-ACCESS"))
        state = mtbf_sync.sync_backend(store, platform, robot_ids=[ROBOT], plan_codes=[PLAN], selected_only=True)
        assert state["pushed"] == len(mine) and not state["rejected"]
        assert ids(row for _, row in platform.rows) == ids(mine)
        assert not mtbf_sync.view(store, robot_id=ROBOT, plan_code="EMPTY")["segments"]
