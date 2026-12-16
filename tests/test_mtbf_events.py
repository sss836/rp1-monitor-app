"""MTBF run events: the pinned id shared with rp1_robot and the platform, union, projection, progress."""

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from rp1_monitor import mtbf_events as core

# Same value in rp1-test-monitor tests/test_mtbf_runs.py and platform backend/tests/test_mtbf_run_events.py.
PINNED_ID = "ff15d9b462413f76a938849b2fb5760c42ef85091e27d5cdc4462555cdf2bb48"
PINNED = {
    "segment_id": "6f1c1b3e-2a4d-4c5e-9f7a-0b1c2d3e4f50", "kind": "checkpoint", "sequence": 1,
    "robot_id": "RP1-ROBOT-01", "source_kind": "simulated", "sn": "SN-测试-001",
    "plan_code": "RP1.3-SYS-001", "action": "DANCE", "scene": "展厅 跳舞", "operator": "op-01",
    "station": "工位-1", "at": "2026-12-11T20:00:00+08:00", "elapsed_seconds": 300.0,
    "data": {"key": {"motor_temperature_max": 52.125, "mos_temperature_max": None,
                     "battery_soc_min": 76.5, "battery_voltage_min": 47.25, "exception_count": 2,
                     "missing_ratio": 0.0125, "observations": 300}},
}
SEGMENT = "0b6c3f4e-1a2b-4c3d-8e9f-001122334455"
OTHER = "1c7d4e5f-2b3c-4d4e-9f0a-112233445566"
T0 = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def key(**overrides):
    return {"motor_temperature_max": 50.0, "mos_temperature_max": 40.0, "battery_soc_min": 70.0,
            "battery_voltage_min": 47.0, "exception_count": 0, "missing_ratio": 0.0, "observations": 300,
            **overrides}


def event(kind, sequence, minutes, *, segment=SEGMENT, action="WALK_UNLOADED", data=None, **identity):
    fields = {"segment_id": segment, "robot_id": "RP1-ROBOT-01", "source_kind": "ros2", "sn": "SN-1",
              "plan_code": "RP1.3-SYS-001", "action": action, "scene": "室内平地", "operator": "op",
              "station": "PC-01", **identity}
    return core.make_event(kind=kind, sequence=sequence, at=(T0 + timedelta(minutes=minutes)).isoformat(),
                           elapsed_seconds=minutes * 60, data={} if data is None else data, **fields)


def ended(minutes, reason="normal", **extra):
    return event("ended", 9, minutes, data={"reason": reason, "fault": "", "key": key(**extra), "raw": None})


def test_pinned_event_id_is_shared_with_robot_and_platform():
    pinned = core.make_event(**PINNED)
    assert pinned["event_id"] == PINNED_ID
    body = json.dumps({"schema": core.SCHEMA, **PINNED}, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode()
    assert hashlib.sha256(body).hexdigest() == PINNED_ID
    assert core.validate(json.loads(core.canonical(pinned))) == pinned
    for change in ({"elapsed_seconds": 300}, {"scene": "改过"}, {"extra": 1}, {"at": "2026-12-11T20:00:00"},
                   {"kind": "started"}, {"action": "WALK"}, {"robot_id": "bad id"}):
        with pytest.raises(ValueError):
            core.validate({**pinned, **change})
    # Pydantic on the robot writes UTC as "Z"; Python 3.10 on the robot must still read it.
    zulu = {**pinned, "at": "2026-12-11T12:00:00Z"}
    assert core.validate({**zulu, "event_id": core.compute_id(zulu)})["at"].endswith("Z")
    assert core.journal_name("RP1-ROBOT-01") == (
        "journal-" + hashlib.sha256(b"RP1-ROBOT-01").hexdigest() + ".jsonl")


def test_merge_keeps_the_union_and_refuses_changed_content():
    started = event("started", 0, 0)
    first = event("checkpoint", 1, 5, data={"key": key()})
    second = event("checkpoint", 2, 10, data={"key": key(observations=600)})
    merged = core.merge([started, first], [first, second], None)
    assert list(merged) == [started["event_id"], first["event_id"], second["event_id"]]
    with pytest.raises(ValueError):
        core.merge([started], [{**first, "scene": "改过"}])
    assert issubclass(core.MtbfIntegrityError, ValueError)


def test_projection_duration_state_and_key_data():
    started, first = event("started", 0, 0), event("checkpoint", 1, 5, data={"key": key()})
    [running] = core.project([first, started], now=T0 + timedelta(minutes=10))
    assert running["state"] == "running" and running["duration_seconds"] == 300.0 and running["key"] == key()
    assert running["started_at"] == T0.isoformat() and running["ended_at"] is None
    [lost] = core.project([started, first], now=T0 + timedelta(minutes=21))
    assert lost["state"] == "lost" and lost["state_label"] == "失联"
    # The connected robot still reports it as its active run (its wall clock may be off).
    [active] = core.project([started, first], now=T0 + timedelta(minutes=21), active=[SEGMENT])
    assert active["state"] == "running"
    fault = event("fault", 2, 6, data={"source": "bms", "level": 40, "message": "过温"})
    stop = event("ended", 3, 7, data={"reason": "interrupted", "fault": "", "key": key(exception_count=1),
                                      "raw": {"sha256": "a" * 64, "bytes": 10}})
    [done] = core.project([started, first, fault, stop], now=T0 + timedelta(days=1))
    assert done["state"] == "interrupted" and done["state_label"] == "人工中断"
    assert done["duration_seconds"] == 420.0 and done["key"]["exception_count"] == 1
    assert done["fault_count"] == 1 and done["faults"] == [fault["data"]] and done["raw"]["bytes"] == 10
    # Seen only from a checkpoint (the start is on another end): still counted from its elapsed time.
    [partial] = core.project([first], now=T0 + timedelta(minutes=6))
    assert not partial["complete_start"] and partial["started_at"] == T0.isoformat()


def test_progress_by_action_against_plan_v1_1_and_sample_plan():
    walk = core.project([event("started", 0, 0), ended(90)], now=T0)
    dance = core.project([event("started", 0, 0, segment=OTHER, action="DANCE"),
                          event("checkpoint", 1, 30, segment=OTHER, action="DANCE", data={"key": key()})],
                         now=T0 + timedelta(minutes=31))
    progress = core.progress(walk + dance)
    rows = {item["action"]: item for item in progress["actions"]}
    assert [item["label"] for item in progress["actions"]] == ["走路", "跑步", "站立", "跳舞", "特技"]
    assert rows["WALK_UNLOADED"]["hours"] == 1.5 and rows["WALK_UNLOADED"]["plan_hours"] == 162
    # The same physical sample ran overlapping segments. Keep both but credit the interval once.
    assert progress["overlap_hours"] == 0.5 and progress["recorded_hours"] == 2.0
    assert rows["DANCE"]["completion"] == 0 and rows["STUNT_ACTION"]["hours"] == 0
    assert progress["hours_total"] == 1.5 and progress["plan_hours"] == 480
    assert progress["completion"] == pytest.approx(1.5 / 480)
    custom = core.progress(walk, plan_task_hours={"WALK_UNLOADED": 3}, plan_hours=10)
    assert custom["actions"][0]["completion"] == 0.5 and custom["actions"][1]["plan_hours"] is None
    assert custom["plan_hours"] == 10.0