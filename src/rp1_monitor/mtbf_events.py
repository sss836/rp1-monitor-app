"""MTBF run events (``rp1.mtbf.run-event.v1``) shared by robot, workstations and platform.

Every event is immutable and addressed by the SHA-256 of its canonical JSON, so each end keeps
the union and nothing is overwritten. These are run records (unverified operating time); a
formal MTBF result still needs a verified, submitted and approved archive on the platform.

Standard library only and Python 3.10 compatible: ``collector_manager`` sends this module to
the robot with the ``mtbf-journal`` runtime action. Keep it in step with rp1-test-monitor
``rp1_robot/mtbf_journal.py`` and the platform ``app/services/mtbf_run_events.py``; the pinned
event id in ``tests/test_mtbf_events.py`` is the same in all three.
"""

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

SCHEMA = "rp1.mtbf.run-event.v1"
KINDS = ("started", "checkpoint", "fault", "ended")
# Plan task codes of the RP1 whole-robot MTBF plan V1.1 (platform backend/scripts/mtbf_samples_v1_1.json).
ACTIONS = {"WALK_UNLOADED": "走路", "DYNAMIC_FAST": "跑步", "STAND_IDLE": "站立", "DANCE": "跳舞",
           "STUNT_ACTION": "特技"}
PLAN_TASK_HOURS = {"WALK_UNLOADED": 162, "DYNAMIC_FAST": 60, "STAND_IDLE": 222, "DANCE": 33, "STUNT_ACTION": 3}
PLAN_SAMPLE_HOURS = 480
END_REASONS = ("normal", "interrupted", "fault", "observer_restarted")
STATE_LABELS = {"running": "运行中", "lost": "失联", "normal": "正常结束", "interrupted": "人工中断",
                "fault": "故障结束", "observer_restarted": "采集服务重启后结束"}
FIELDS = ("schema", "event_id", "segment_id", "kind", "sequence", "robot_id", "source_kind", "sn",
          "plan_code", "action", "scene", "operator", "station", "at", "elapsed_seconds", "data")
IDENTITY = ("segment_id", "robot_id", "source_kind", "sn", "plan_code", "action", "scene", "operator", "station")
KEY_FIELDS = ("motor_temperature_max", "mos_temperature_max", "battery_soc_min", "battery_voltage_min",
              "exception_count", "missing_ratio", "observations")
TEXT_LIMITS = {"sn": 96, "plan_code": 64, "scene": 200, "operator": 64, "station": 100}
FAULT_SOURCE = 64
FAULT_TEXT = 300
ROBOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
MAX_DATA_BYTES = 16 * 1024
MAX_COPY_BYTES = (1 << 63) - 1  # File offsets and SQLite receipt lengths are signed int64.
STALE_AFTER = timedelta(minutes=15)


class MtbfIntegrityError(ValueError):
    """The same event id arrived with different content on two ends."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def compute_id(event):
    return hashlib.sha256(canonical({k: v for k, v in event.items() if k != "event_id"})).hexdigest()


def seconds(value):
    """Elapsed seconds are JSON floats with 3 decimals; an int would hash differently."""
    return float(round(float(value), 3))


def parse_at(value):
    # Pydantic writes UTC as "Z", which datetime.fromisoformat only accepts from Python 3.11.
    return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)


def _text(value, limit, *, required=False):
    if not isinstance(value, str) or len(value) > limit or (required and not value):
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in value)


def _number(value):
    return value is None or (isinstance(value, float) and math.isfinite(value))


def valid_key(key):
    return (isinstance(key, dict) and set(key) == set(KEY_FIELDS)
            and all(_number(key[name]) for name in KEY_FIELDS
                    if name not in {"exception_count", "observations"})
            and (key["missing_ratio"] is None or 0 <= key["missing_ratio"] <= 1)
            and all(isinstance(key[name], int) and not isinstance(key[name], bool) and key[name] >= 0
                    for name in ("exception_count", "observations")))


def validate(event):
    """Return the event unchanged, or raise ValueError naming the broken rule (robot rules)."""
    if not isinstance(event, dict) or set(event) != set(FIELDS):
        raise ValueError("MTBF事件字段不完整或含多余字段")
    if not isinstance(event["action"], str) or event["schema"] != SCHEMA or event["kind"] not in KINDS or event["action"] not in (*ACTIONS, "PENDING"):
        raise ValueError("MTBF事件版本、类型或动作无效")
    try:
        if str(UUID(event["segment_id"])) != event["segment_id"]:
            raise ValueError
        at = parse_at(event["at"])
    except (TypeError, ValueError, AttributeError):
        raise ValueError("MTBF事件的运行段编号或时间无效") from None
    if at.tzinfo is None or len(event["at"]) > 64:
        raise ValueError("MTBF事件时间必须带时区")
    sequence = event["sequence"]
    if not isinstance(sequence, int) or isinstance(sequence, bool) or not 0 <= sequence <= 2147483647 or (
            event["kind"] == "started") != (sequence == 0):
        raise ValueError("MTBF事件序号无效")
    elapsed = event["elapsed_seconds"]
    if not isinstance(elapsed, float) or not math.isfinite(elapsed) or not 0 <= elapsed < 1e9 or seconds(elapsed) != elapsed:
        raise ValueError("MTBF事件运行秒数必须是保留3位小数的浮点数")
    if not isinstance(event["robot_id"], str) or not ROBOT_ID.fullmatch(event["robot_id"]):
        raise ValueError("MTBF事件机器人编号无效")
    if event["source_kind"] not in ("ros2", "simulated"):
        raise ValueError("MTBF事件数据来源无效")
    if not all(_text(event[name], limit, required=name == "plan_code") for name, limit in TEXT_LIMITS.items()):
        raise ValueError("MTBF事件文字字段无效")
    data = event["data"]
    if not isinstance(data, dict) or len(canonical(data)) > MAX_DATA_BYTES:
        raise ValueError("MTBF事件数据无效或过大")
    kind = event["kind"]
    if kind == "checkpoint" and (set(data) != {"key"} or not valid_key(data["key"])):
        raise ValueError("检查点须只含关键数据")
    if kind == "ended":
        raw = data.get("raw")
        if (set(data) != {"reason", "fault", "key", "raw"} or data["reason"] not in END_REASONS
                or not _text(data["fault"], FAULT_TEXT) or not valid_key(data["key"])
                or not (raw is None or (isinstance(raw, dict) and set(raw) == {"sha256", "bytes"}
                                        and isinstance(raw["sha256"], str) and HEX64.fullmatch(raw["sha256"])
                                        and isinstance(raw["bytes"], int) and raw["bytes"] > 0))):
            raise ValueError("结束事件字段无效")
    if kind == "fault" and (set(data) != {"source", "level", "message"} or not _text(data["source"], FAULT_SOURCE)
                            or not isinstance(data["level"], int) or not _text(data["message"], FAULT_TEXT)):
        raise ValueError("故障事件字段无效")
    if kind == "started" and data != {}:
        raise ValueError("开始事件不带数据")
    if not isinstance(event["event_id"], str) or event["event_id"] != compute_id(event):
        raise ValueError("MTBF事件编号与内容不符")
    return event


def make_event(**fields):
    event = {"schema": SCHEMA, **fields, "elapsed_seconds": seconds(fields["elapsed_seconds"])}
    event["event_id"] = compute_id(event)
    return validate(event)


def journal_name(robot_id):
    """File name of the robot's journal in ~/.local/share/rp1-factory-results/mtbf/."""
    return "journal-" + hashlib.sha256(robot_id.encode("utf-8")).hexdigest() + ".jsonl"


def merge(*sources):
    """Union by event id; the same id with other content is an integrity error, never a choice."""
    merged = {}
    for source in sources:
        for raw in source or ():
            event = validate(raw)
            prior = merged.get(event["event_id"])
            if prior is not None and prior != event:
                raise MtbfIntegrityError("同一MTBF运行事件在不同端内容不一致，请保留各端记录并联系管理员")
            merged[event["event_id"]] = event
    return merged


def time_key(value):
    return parse_at(value) if isinstance(value, str) else value


def segment_status(row, now, active):
    """Re-evaluate the time-dependent parts even for a cached projection."""
    delta = now - parse_at(row["last_at"])
    row["clock_skew"] = delta < -STALE_AFTER
    if row["ended_at"] is None:
        state = "running" if row["segment_id"] in active or abs(delta) <= STALE_AFTER else "lost"
        row.update(state=state, state_label=STATE_LABELS[state])
    return row


def project(events, *, now=None, active=()):
    """One row per run segment.

    Duration is the largest ``elapsed_seconds`` (robot monotonic clock). A segment with an
    ``ended`` event is finished; without one it is lost when its newest event is older than
    15 minutes, unless the connected robot reports it as its active run (``active``), which also
    covers a robot wall clock that is off. Key data come from ``ended``, else the latest checkpoint.
    """
    now = now or datetime.now(timezone.utc)
    active = set(active)
    groups = {}
    for event in events:
        groups.setdefault(event["segment_id"], []).append(event)
    segments = []
    for segment_id, items in groups.items():
        items = sorted({e["event_id"]: e for e in items}.values(),
                       key=lambda e: (e["sequence"], e["event_id"]))
        issues = []
        if any(prev["sequence"] == item["sequence"] for prev, item in zip(items, items[1:])):
            issues.append("相同序号有不同事件")
        if any(prev["elapsed_seconds"] > item["elapsed_seconds"] for prev, item in zip(items, items[1:])):
            issues.append("经过时间倒退")
        if sum(e["kind"] == "ended" for e in items) > 1:
            issues.append("多个结束事件")
        if any(e["kind"] == "ended" for e in items[:-1]):
            issues.append("结束后仍有事件")
        started = next((e for e in items if e["kind"] == "started"), None)
        ended = next((e for e in reversed(items) if e["kind"] == "ended"), None)
        head = started or items[0]
        checkpoints = [e for e in items if e["kind"] == "checkpoint"]
        latest = max(items, key=lambda e: (e["elapsed_seconds"], e["sequence"]))
        last_at = max(parse_at(e["at"]) for e in items)
        started_at = (parse_at(started["at"]) if started
                      else parse_at(head["at"]) - timedelta(seconds=head["elapsed_seconds"]))
        if ended:
            state = ended["data"]["reason"]
        elif segment_id in active or abs(now - last_at) <= STALE_AFTER:
            state = "running"
        else:
            state = "lost"
        key = ended["data"]["key"] if ended else (checkpoints[-1]["data"]["key"] if checkpoints else None)
        segments.append({
            **{field: head[field] for field in IDENTITY},
            "started_at": started_at.isoformat(),
            "ended_at": ended["at"] if ended else None,
            "last_at": last_at.isoformat(),
            "duration_seconds": (ended or latest)["elapsed_seconds"],
            "state": state,
            "state_label": STATE_LABELS[state],
            "end_fault": ended["data"]["fault"] if ended else "",
            "key": key,
            "raw": ended["data"]["raw"] if ended else None,
            "issues": issues,
            "event_digest": hashlib.sha256("".join(sorted(e["event_id"] for e in items)).encode()).hexdigest(),
            "clock_skew": now - last_at < -STALE_AFTER,
            "marker_count": sum(e["kind"] == "fault" and e["data"]["source"] == "incident" for e in items),
            "fault_count": sum(e["kind"] == "fault" for e in items),
            "faults": [e["data"] for e in items if e["kind"] == "fault"][-20:],
            "checkpoints": len(checkpoints),
            "event_count": len(items),
            "complete_start": started is not None,
        })
    segments.sort(key=lambda s: (time_key(s["started_at"]), s["segment_id"]))
    return segments


def with_prior_coverage(segments):
    """For one SN, allocate overlaps before partitioning records by plan.

    The reporting copy carries a lower bound for time credit. The actual start,
    duration and raw events are unchanged even when all of a run overlaps.
    """
    starts = {}
    measured_intervals(segments, credit_bounds=starts)
    return [{**row, "_credit_from": starts[row["segment_id"]]} if row["segment_id"] in starts else row
            for row in segments]


def measured_intervals(segments, *, credit_bounds=None):
    """One sample, once per instant. Keep all source rows for inspection."""
    live = [s for s in segments if s["source_kind"] == "ros2"]
    until = None
    overlaps = excluded = 0.0
    credited = []
    for s in sorted(live or segments, key=lambda v: (time_key(v["started_at"]), v["segment_id"])):
        key = s.get("key") or {}
        duration = s["duration_seconds"]
        if s.get("issues") or not s["complete_start"] or not key.get("observations") or key.get("missing_ratio") == 1:
            excluded += duration
            continue
        start = s["started_at"]
        if isinstance(start, str):
            start = parse_at(start)
        end = start + timedelta(seconds=duration)
        begin = max(s.get("_credit_from", start), until or start, start)
        if credit_bounds is not None and begin > start:
            credit_bounds[s["segment_id"]] = begin
        overlaps += max(0, (min(end, begin) - start).total_seconds())
        if end > begin:
            credited.append((s["action"], begin, end))
            until = end
    return credited, {
        "source_kind": "ros2" if live else ("simulated" if segments else None),
        "recorded_hours": sum(s["duration_seconds"] for s in live or segments) / 3600,
        "simulated_hours": sum(s["duration_seconds"] for s in segments if s["source_kind"] == "simulated") / 3600,
        "overlap_hours": overlaps / 3600,
        "excluded_hours": excluded / 3600,
    }


def progress(segments, *, plan_task_hours=None, plan_hours=None, default_plan=True):
    """Hours per action of one sample's segments against its plan (default: plan V1.1)."""
    plan = {code: float(hours) for code, hours in (plan_task_hours or (PLAN_TASK_HOURS if default_plan else {})).items() if code in ACTIONS}
    done = {code: 0.0 for code in ACTIONS}
    intervals, audit = measured_intervals(segments)
    for action, start, end in intervals:
        if action == "PENDING":
            continue
        done[action] += (end - start).total_seconds() / 3600
    total = sum(done.values())
    target = float(plan_hours) if plan_hours else (PLAN_SAMPLE_HOURS if default_plan else None)
    return {
        **audit,
        "actions": [{"action": code, "label": label, "hours": done[code], "plan_hours": plan.get(code),
                     "completion": done[code] / plan[code] if plan.get(code) else None}
                    for code, label in ACTIONS.items()],
        "hours_total": total, "plan_hours": target, "completion": total / target if target else None,
    }
