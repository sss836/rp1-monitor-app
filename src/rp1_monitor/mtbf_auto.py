"""SN-based MTBF recording. Only automatically started segments enter this outbox.

An observer hashes plan_code into every event. A disconnected start therefore uses a
stable SN key. On reconnection the research service indexes the *original* payload under
the uniquely bound sample. Never rewrite or re-hash a historical observation.
"""
from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from datetime import datetime, timezone

from . import mtbf_sync as sync


def sn_code(sn):
    return "AUTO-SN-" + hashlib.sha256(sn.encode("utf-8")).hexdigest()[:32]


def matches(plans, sn):
    return [plan for plan in plans if sn and plan.get("serial_number") == sn]


def resolve(identity, plans, *, active_code=""):
    sn = identity["sn"]
    if not sn or identity["conflict"]:
        return {**identity, "plan_code": "", "plan_label": "", "matched_code": ""}
    found = matches(plans, sn)
    code = found[0]["plan_code"] if len(found) == 1 else ""
    if not found:
        label = "按 SN 记录 · 等待计划关联"
    elif not code:
        label = "同一 SN 对应多个样品 · 仅本地记录，待核对"
    elif active_code and active_code not in (code, sn_code(sn)):
        label = "当前段的计划与最新绑定不同 · 保留原段，待核对"
    else:
        label = "当前无生效计划 · 仅累计实测" if found[0].get("test_plan", {}) is None else code
        if found[0].get("editable") is not True:
            label += " · 当前账号只读"
    return {**identity, "plan_code": active_code or code or sn_code(sn),
            "matched_code": code, "plan_label": label}


def enroll(store, run, site, account):
    """Called in the same SQLite transaction as the durable start intent."""
    if not site:
        return
    owner = sync.platform_scope(account) if account else ""
    store.db.execute("""INSERT OR IGNORE INTO mtbf_auto_segments
        (segment_id,robot_id,serial,plan_code,site,owner) VALUES(?,?,?,?,?,?)""",
        (run["segment_id"], run["robot_id"], run["sn"], run["plan_code"], site, owner))


def count(store, site, account):
    if not site:
        return 0
    owner = sync.platform_scope(account) if account else ""
    with store.lock:
        return store.db.execute("""SELECT count(*) FROM mtbf_auto_segments a
            JOIN mtbf_events e USING(segment_id,robot_id,plan_code)
            WHERE e.on_backend=0 AND a.site=? AND a.owner IN ('',?)""", (site, owner)).fetchone()[0]


def pending(store, site, account, plans):
    """Only journaled, real events from enrolled segments at this site, under a fresh grant.

    An offline segment has no owner yet. Pin it to its first authorized research
    session before network I/O: a retry cannot silently switch users after a timeout.
    """
    if not site or not account:
        return []
    owner = sync.platform_scope(account)
    result = []
    with store.lock, store.db:
        candidates = store.db.execute("""SELECT DISTINCT a.segment_id,a.serial,a.plan_code
            FROM mtbf_auto_segments a JOIN mtbf_events e USING(segment_id,robot_id,plan_code)
            WHERE e.on_backend=0 AND a.site=? AND a.owner IN ('',?)
            ORDER BY a.segment_id""", (site, owner)).fetchall()
        for segment, sn, code in candidates:
            found = matches(plans, sn)
            if code != sn_code(sn):
                found = [item for item in found if item["plan_code"] == code]
            if (len(found) != 1 or found[0].get("editable") is not True
                    or code not in (sn_code(sn), found[0]["plan_code"])):
                continue
            claimed = store.db.execute("""UPDATE mtbf_auto_segments SET owner=?
                WHERE segment_id=? AND site=? AND owner IN ('',?)""", (owner, segment, site, owner))
            if not claimed.rowcount:
                continue
            rows = store.db.execute("""SELECT e.payload FROM mtbf_events e
                JOIN mtbf_auto_segments a USING(segment_id,robot_id,plan_code)
                WHERE e.segment_id=? AND e.on_backend=0""", (segment,))
            for row in rows:
                event = json.loads(row[0])
                if event["sn"] == sn and event["source_kind"] == "ros2":
                    result.append(event)
    return result


def _boundary(value, default):
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("invalid MTBF membership boundary")
    at = sync.core.parse_at(value)
    if at.tzinfo is None:
        raise ValueError("MTBF membership boundary missing zone")
    return at


def _periods(windows):
    """UTC-aware, half-open intervals supplied by the server, never receipt time."""
    if not isinstance(windows, list) or not windows:
        raise ValueError("missing MTBF membership windows")
    result = []
    for window in windows:
        if not isinstance(window, dict) or not {"start", "end"} <= window.keys():
            raise ValueError("invalid MTBF membership interval")
        start = _boundary(window["start"], datetime.min.replace(tzinfo=timezone.utc))
        end = _boundary(window["end"], datetime.max.replace(tzinfo=timezone.utc))
        if start >= end:
            raise ValueError("invalid MTBF membership dates")
        result.append((start, end))
    result.sort()
    if any(right[0] < left[1] for left, right in zip(result, result[1:])):
        raise ValueError("overlapping MTBF membership")
    return result


def plan_items(response):
    """Validate a complete managed response before changing the account cache or sending events.

    The legacy API used sample-level quotas. In managed responses a null test_plan
    explicitly cancels those quotas; it does not mean "reuse old sample targets".
    """
    items = response["items"]
    if response.get("managed_plans") is not True:
        return items
    normalized = []
    codes = set()
    try:
        for item in items:
            if (not isinstance(item, dict) or not sync.core._text(item.get("plan_code"), 64, required=True)
                    or item["plan_code"] in codes or "test_plan" not in item):
                raise ValueError("invalid MTBF sample identity")
            codes.add(item["plan_code"])
            plan = item["test_plan"]
            if plan is None:
                normalized.append({**item, "plan_hours": None, "plan_task_hours": {}})
                continue
            if (not isinstance(plan, dict) or not sync.core._text(plan.get("name"), 256, required=True)
                    or not sync.core._text(plan.get("code"), 128, required=True)
                    or type(plan.get("version")) is not int or plan["version"] < 1):
                raise ValueError("invalid MTBF plan identity")
            tasks = plan.get("task_hours")
            hours = plan.get("hours")
            if (not isinstance(tasks, dict) or not tasks.keys() <= sync.core.ACTIONS.keys()
                    or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
                           for v in (hours, *tasks.values()))
                    or not hours or not math.isclose(hours, sum(tasks.values()))):
                raise ValueError("invalid MTBF plan hours")
            _periods(plan.get("windows"))
            normalized.append({**item, "plan_hours": hours, "plan_task_hours": tasks})
    except (ValueError, OverflowError) as error:
        raise sync.MtbfSyncError("mtbf_platform_invalid", "平台返回的测试计划信息不完整，请核对大屏计划") from error
    return normalized


def test_plan(plan, *, identified):
    """An offline SN is pending, never a default plan member."""
    if plan:
        value = plan.get("test_plan")
        if isinstance(value, dict) and value.get("code") and isinstance(value.get("task_hours"), dict):
            return {**value, "provisional": False}
        return None
    if identified:
        return {"name": "等待计划关联", "code": "", "provisional": True, "hours": None, "task_hours": {}}
    return None


def plan_segments(plan, segments, *, sample_code, serial):
    """Attribute once at segment start, including a run that ends under another plan."""
    if not plan or "windows" not in plan:
        return segments
    if not serial or not sample_code:
        return []
    periods = _periods(plan["windows"])
    starts = [start for start, _ in periods]
    codes = {sample_code, sn_code(serial)}
    result = []
    actual = [row for row in segments if row["source_kind"] == "ros2" and row["sn"] == serial
              and row["plan_code"] in codes and row["complete_start"]]
    for row in sync.core.with_prior_coverage(actual):
        at = sync.core.parse_at(row["started_at"])
        index = bisect_right(starts, at) - 1
        if index >= 0 and at < periods[index][1]:
            result.append(row)
    return result
