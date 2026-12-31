"""Version-based retesting. Keep this pure rule identical on the PC and manufacturing API."""

import hashlib
import json
import re
from datetime import datetime, timezone

_RELEASE = re.compile(r"(?:[0-9]+\.[0-9]+\.[0-9]+-trunk-)?([0-9]+\.[0-9]+\.[0-9]+)")


def utc(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _valid(fields):
    if not isinstance(fields, dict) or fields.get("duplicate") or fields.get("BOARD") != "robopi2":
        return None
    raw = fields.get("VERSION")
    if isinstance(raw, str) and len(raw) <= 96 and fields.get("REVISION") == raw:
        match = _RELEASE.fullmatch(raw)
        if match:
            return tuple(map(int, match[1].split(".")))
    return None


def version(env):
    """Compare the product version only, never build prefixes, UUIDs, Git or OS instance IDs."""
    if not isinstance(env, dict) or env.get("changed"):
        return None
    image, runtime = env.get("image"), env.get("runtime")
    v = _valid(image)
    if v and _valid(runtime) == v and image["VERSION"] == runtime["VERSION"]:
        return v
    return None


def report_version(report):
    details, facts = report.get("details") or {}, report.get("factory_observations") or {}
    if not isinstance(details, dict) or not isinstance(facts, dict):
        return None
    info = details.get("snapshot")
    env = facts.get("environment")
    if "environment" in facts:
        if not (v := version(env)):
            return None
        if info and (_valid(info) != v or env["image"]["VERSION"] != info["VERSION"]):
            return None
        return v
    # Earlier RP002s have only a factory snapshot. It can establish a baseline,
    # but cannot by itself prove which version the robot now runs.
    return _valid(info)


def parameter_time(row):
    """Do not turn a later review, cache restore, or upload into a new measurement."""
    if row.get("source_kind") != "ros2":
        return None
    times = re.findall(r"观察时间：([^。\n]+)。", str(row.get("actual_result") or ""))
    return utc(times[0]) if len(times) == 1 else None


def evaluate(sn, robot, documents, batch, parameter, *, opened=None, cutoff=None):
    """Deduplicate and order actual reads. Re-observing a release never moves its start."""
    reads = {}
    refs = {}
    chosen = set()

    def add(stamp, v, confirmed):
        when = utc(stamp)
        if not v or not when or (opened and when < opened) or (cutoff and when > cutoff):
            return
        readings = reads.setdefault(when, {})
        readings[v] = readings.get(v, False) or confirmed

    for doc in documents:
        if doc["sn"] != sn:
            continue
        for reading in doc.get("image_readings") or ():
            if (
                isinstance(reading, dict)
                and doc.get("cycle_id")
                and reading.get("cycle_id") == doc["cycle_id"]
                and reading.get("robot_id") == robot
                and reading.get("sn") == sn
                and reading.get("source_kind") == "ros2"
            ):
                add(reading.get("at"), version(reading.get("environment")), True)
        tables = doc["tables"]
        for row in tables.get("board_evidence", ()):
            if row["plugin_id"] != "RP002" or row["sn"] != sn:
                continue
            if row["sha256"] != hashlib.sha256(row["payload"].encode()).hexdigest():
                raise ValueError("镜像原件校验失败")
            report = json.loads(row["payload"])
            if (
                not isinstance(report, dict)
                or report.get("robot_id") != robot
                or report.get("source_kind") != "ros2"
                or report.get("simulated")
                or report.get("report_id") != row["report_id"]
                or report.get("sn", sn) != sn
                or report.get("id", "RP002") != "RP002"
                or report.get("result") not in ("pass", "fail", "needs_review")
            ):
                continue
            v = report_version(report)
            when = report.get("created_at")
            refs[row["sha256"]] = (v, utc(when))
            add(when, v, bool(v and (report.get("factory_observations") or {}).get("environment")))
        for row in tables.get("board_assessments", ()):
            if not batch or row["sha256"] != batch or row["sn"] != sn:
                continue
            doc_row = json.loads(row["payload"])
            doc_row.pop("assessed_at", None)
            raw = json.dumps(doc_row, ensure_ascii=False, sort_keys=True, allow_nan=False)
            if hashlib.sha256(raw.encode()).hexdigest() != batch:
                raise ValueError("自检批次摘要不一致")
            if doc_row.get("batch_id"):
                chosen.add(doc_row["inputs"].get("RP002"))
    previous = current = since = None
    for when, versions in sorted(reads.items()):
        if len(versions) != 1:
            continue
        v, confirmed = next(iter(versions.items()))
        if current is None:
            current = v
        elif v != current and confirmed:
            previous, current, since = current, v, when
    if not previous or current <= previous:
        return None
    measured = set()
    if len(chosen) == 1:
        v, stamp = refs.get(next(iter(chosen)), (None, None))
        if v == current and stamp and since <= stamp and (not cutoff or stamp <= cutoff):
            measured.add("SYS-001")
    if parameter and since <= parameter and (not cutoff or parameter <= cutoff):
        measured.add("SYS-004")
    return dict(
        previous=".".join(map(str, previous)),
        version=".".join(map(str, current)),
        since=since.isoformat(),
        required=[k for k in ("SYS-001", "SYS-004") if k not in measured],
    )
