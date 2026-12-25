"""Operator observations attached to immutable end events, local to the workstation."""

import json
from datetime import datetime, timedelta, timezone

from . import mtbf_events as core

# The v1 observer requires a nonempty routing key. This is never a platform plan.
DAILY = "@local/daily"
CAUSES = ("硬件", "算法", "结构", "软件", "待定位")
COLUMNS = ("has_issue", "cause", "phenomenon", "log", "repair", "saved_at", "end_event")
SCHEMA = """
CREATE TABLE IF NOT EXISTS mtbf_results (
    segment_id TEXT PRIMARY KEY, end_event TEXT UNIQUE NOT NULL,
    has_issue INTEGER NOT NULL CHECK (has_issue IN (0,1)),
    cause TEXT, phenomenon TEXT, log TEXT, repair INTEGER, saved_at TEXT NOT NULL,
    CHECK ((has_issue=0 AND cause IS NULL AND phenomenon IS NULL AND log IS NULL AND repair IS NULL)
        OR (has_issue=1 AND cause IS NOT NULL AND phenomenon IS NOT NULL AND repair IN (0,1))));
"""


def can_report(row):
    return bool(row and row.get("ended_at") and row.get("complete_start") and not row.get("issues")
                and row.get("source_kind") == "ros2" and row.get("plan_code") != DAILY
                and (row.get("state") in {"interrupted", "normal", "fault"} or (row.get("state") == "observer_restarted" and row.get("raw")))
                and row.get("has_issue") is None)


def validate(data):
    if not isinstance(data, dict) or type(data.get("has_issue")) is not bool:
        raise ValueError("请选择本次记录是否存在问题")
    if not data["has_issue"]:
        return {"has_issue": False}
    if data.get("cause") not in CAUSES:
        raise ValueError("请选择问题原因，暂不明确时可选待定位")
    text, log = data.get("phenomenon"), data.get("log", "")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 2000:
        raise ValueError("请填写故障现象，最多 2000 字")
    if not isinstance(log, str) or len(log.strip()) > 16000:
        raise ValueError("故障日志最多 16000 字")
    if type(data.get("repair")) is not bool:
        raise ValueError("请选择是否需要维修")
    return {"has_issue": True, "cause": data["cause"], "phenomenon": text.strip(),
            "log": log.strip(), "repair": data["repair"]}


def read(store, identifier):
    with store.lock:
        row = store.db.execute(f"SELECT {','.join(COLUMNS)} FROM mtbf_results WHERE segment_id=?",
                               (identifier,)).fetchone()
    if not row:
        return None
    result = {k: v for k, v in zip(COLUMNS, row) if v is not None}
    for name in ("has_issue", "repair"):
        if name in result:
            result[name] = bool(result[name])
    return result


def save(store, request, *, account=None, actor=""):
    """Require the exact original segment and end, even if a different robot is now connected."""
    answer = validate(request.get("answer"))
    identifier = request.get("segment_id")
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        events = [json.loads(raw) for raw, in store.db.execute(
            "SELECT payload FROM mtbf_events WHERE segment_id=?", (identifier,))]
        row = core.project(events)[0] if events else None
        if not can_report(row) or any(request.get(k) != row[k] for k in
                                     ("robot_id", "plan_code", "sn", "event_digest")):
            raise ValueError("本段尚未结束或记录已变化，请同步后在运行段中重新选择")
        end = next(e["event_id"] for e in events if e["kind"] == "ended")
        existing=read(store,identifier)
        store.db.execute("""INSERT INTO mtbf_results
            (segment_id,has_issue,cause,phenomenon,log,repair,saved_at,end_event)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(segment_id) DO NOTHING""",
            (identifier, *(answer.get(k) for k in COLUMNS[:5]), datetime.now(timezone.utc).isoformat(), end))
        result = read(store, identifier)
        if result["end_event"] != end or any(result.get(k) != v for k, v in answer.items()):
            raise ValueError("本段已登记，未覆盖原记录。请查看事件详情")
        if account is not None and row["sn"] and not existing:
            from . import mtbf_flow
            scope=mtbf_flow.owner(account)
            row["end_event"]=end
            mtbf_flow.record(store,row,scope,"report",answer,actor or row["operator"] or row["station"] or "现场登记",at=result["saved_at"])
    return result


def summary(store, segments, visible, now):
    """Use the same overlap and quality rules as the cumulative chart. Split at local midnight."""
    now = (now or datetime.now(timezone.utc)).astimezone()
    midnight = datetime.combine(now.date(), datetime.min.time()).astimezone()
    tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time()).astimezone()
    today = dict.fromkeys(core.ACTIONS, 0.0)
    for action, start, end in core.measured_intervals(segments)[0]:
        if action == "PENDING":
            continue
        today[action] += max(0, (min(tomorrow, end) - max(midnight, start)).total_seconds())
    scoped = {s["segment_id"] for s in segments}
    identifiers = scoped.union(s["segment_id"] for s in visible)
    answers = {}
    if identifiers:
        with store.lock:
            for identifier, problem, repair in store.db.execute("SELECT segment_id,has_issue,repair FROM mtbf_results"):
                if identifier in identifiers:
                    answers[identifier] = (bool(problem), bool(repair))
    for row in [*segments,*visible]:
        if row.get("report") is not None:
            answers[row["segment_id"]] = (row["report"]["has_issue"],row["report"].get("repair",False))
    for row in visible:
        row["in_summary"] = row["segment_id"] in scoped
        if row["segment_id"] in answers:
            row["has_issue"] = answers[row["segment_id"]][0]
    reported = [answers[row["segment_id"]] for row in segments if row["segment_id"] in answers
                and row["source_kind"] == "ros2" and not row["issues"]]
    return {"today": today, "issues": sum(issue for issue, _ in reported),
            "repairs": sum(repair for _, repair in reported)}
