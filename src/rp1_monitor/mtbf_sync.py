"""MTBF run records on this desktop: union of the robot run journal, this desktop and the platform.

Events are immutable and content-addressed (``mtbf_events``), so every end keeps the union and it
does not matter which desktop meets which robot first. These are run records (unverified operating
time); a formal MTBF result still needs a verified, submitted and approved archive.

- Robot: the observer's journal, read and (after a reimage) restored through the station
  ``mtbf-journal`` route. Starting and ending a run segment use the observer's
  ``/api/v1/mtbf/runs`` through the same tunnel; ending only ends the recording, never a policy.
- Platform: ``/api/v1/mtbf-runs`` with the research session. Without a session only the robot and
  this desktop are synced; pending events go up at the first sync after login.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode
from uuid import UUID

import httpx

from . import mtbf_events as core
from .deploy_policy import station_headers
from .factory_client import FactoryClient, FactoryClientError, _local_url

# Sync metadata, not test records: no column is called ``sn``, so the record-change triggers of
# ``local_records.initialize_index`` never treat these tables as sample records.
SCHEMA = """
CREATE TABLE IF NOT EXISTS mtbf_events (
    event_id TEXT PRIMARY KEY, segment_id TEXT NOT NULL, robot_id TEXT NOT NULL, plan_code TEXT NOT NULL,
    payload TEXT NOT NULL, on_robot INTEGER NOT NULL DEFAULT 0, on_backend INTEGER NOT NULL DEFAULT 0,
    backend_error TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS mtbf_events_robot ON mtbf_events(robot_id);
CREATE INDEX IF NOT EXISTS mtbf_events_plan ON mtbf_events(plan_code);
CREATE INDEX IF NOT EXISTS mtbf_events_segment ON mtbf_events(segment_id);
CREATE TABLE IF NOT EXISTS mtbf_cursors (
    side TEXT NOT NULL, scope TEXT NOT NULL, journal TEXT NOT NULL, position INTEGER NOT NULL,
    tail TEXT NOT NULL, checked_at TEXT NOT NULL, PRIMARY KEY(side, scope));
CREATE TABLE IF NOT EXISTS mtbf_plans (plan_code TEXT PRIMARY KEY, payload TEXT NOT NULL, checked_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mtbf_status (
    scope TEXT NOT NULL, side TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(scope, side));
"""
BATCH = 256
ROBOT_PAGE = 2000
PLATFORM_PAGE = 1000
RUNS_PATH = "/api/v1/mtbf/runs"
BASE = "/api/v1/mtbf-runs"
RUN_FIELDS = ("segment_id", "robot_id", "source_kind", "sn", "plan_code", "action", "scene", "operator", "station")
RUN_STATES = ("recording", "sealed", "interrupted", "fault")
CONTEXT_FIELDS = ("robot_id", "relay_url", "station_url", "station_token_file")
RECENT = 20


class MtbfSyncError(ValueError):
    """A reason the executor can act on; ``code`` is stable for the desktop UI."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def start_request(run):
    """The observer's ``MtbfRunStart`` body, checked here so the executor gets a clear message."""
    if not isinstance(run, dict) or set(run) != set(RUN_FIELDS):
        raise ValueError("开始运行段需要计划、动作和场景")
    body = {name: run[name].strip() if isinstance(run[name], str) else run[name] for name in RUN_FIELDS}
    try:
        if str(UUID(body["segment_id"])) != body["segment_id"]:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("运行段编号无效") from None
    if not isinstance(body["robot_id"], str) or not core.ROBOT_ID.fullmatch(body["robot_id"]):
        raise ValueError("机器人编号无效")
    if body["source_kind"] not in ("ros2", "simulated"):
        raise ValueError("数据来源无效")
    if body["action"] not in core.ACTIONS:
        raise ValueError("请选择走路、跑步、站立、跳舞或特技")
    if not body["plan_code"]:
        raise ValueError("请选择或填写计划样品编号")
    if not all(core._text(body[name], limit) for name, limit in core.TEXT_LIMITS.items()):
        raise ValueError("SN、计划编号、场景、执行人或工位过长，或含控制字符（场景最多200字）")
    return body


class RobotMtbfClient(FactoryClient):
    """The observer's MTBF run routes, directly through a tunnel; no policy or motor command."""

    @staticmethod
    def _status(response):
        if 200 <= response.status_code < 300:
            return
        detail = ""
        if response.status_code in {409, 507}:
            # The observer's own reason (for example "已有运行段在记录"), bounded and plain text.
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > 4096:
                    break
            try:
                value = json.loads(bytes(body)).get("detail")
            except (ValueError, AttributeError):
                value = None
            if isinstance(value, str) and core._text(value, 300, required=True):
                detail = value
        message = {
            404: "采集端没有该运行段，或采集端早于0.4.3、尚不支持MTBF运行记录",
            409: detail or "运行段状态已变化；请同步后核对当前运行段",
            422: "运行段请求格式无效；请核对计划、动作和场景",
            507: detail or "采集端磁盘不足或运行日志不可写；已有原始数据保留",
        }.get(response.status_code, "采集端MTBF运行请求未成功；请核对采集端状态")
        status = response.status_code if response.status_code in {404, 409, 422, 507} else 502
        raise FactoryClientError(message, status)

    def _run(self, value, segment_id=None):
        if (not isinstance(value, dict) or not isinstance(value.get("segment_id"), str)
                or value.get("state") not in RUN_STATES or value.get("action") not in core.ACTIONS):
            raise FactoryClientError("采集端返回的MTBF运行段格式无效")
        self._check_identity(value)
        if segment_id is not None and value["segment_id"] != str(segment_id):
            raise FactoryClientError("采集端返回了其他运行段；已有记录保留", 409)
        return value

    def runs(self):
        with self._client() as client:
            self._probe(client)
            result = self._json(client, "GET", RUNS_PATH)
            segments = result.get("segments")
            if not isinstance(segments, list):
                raise FactoryClientError("采集端MTBF运行段列表格式无效")
            result["segments"] = [self._run(segment) for segment in segments]
            active = result.get("active_segment_id")
            if active is not None and active not in {segment["segment_id"] for segment in segments}:
                raise FactoryClientError("采集端MTBF运行段列表格式无效")
            return result

    def start(self, run):
        try:
            body = start_request(run)
        except ValueError as exc:
            raise FactoryClientError(str(exc), 422) from None
        with self._client() as client:
            self._probe(client)
            self._check_identity(body)
            result = self._run(self._json(client, "POST", RUNS_PATH, json=body), body["segment_id"])
            if any(result.get(name) != value for name, value in body.items()):
                raise FactoryClientError("采集端返回的计划、动作或场景与开始请求不一致", 409)
            return result

    def end(self, segment_id, reason="normal"):
        """End exactly this run segment's recording; the robot keeps running its policy."""
        identifier = str(UUID(str(segment_id)))
        if reason not in ("normal", "interrupted"):
            raise FactoryClientError("结束原因无效", 422)
        with self._client() as client:
            self._probe(client)
            path = f"{RUNS_PATH}/{identifier}/end"
            result = self._run(self._json(client, "POST", path, json={"reason": reason}), identifier)
            if result["state"] == "recording" or result.get("ended_at") is None:
                raise FactoryClientError("采集端尚未确认运行段结束；请同步后核对", 409)
            return result


def robot_context(value):
    """The connected robot as the station knows it, or None (not connected / not a real robot)."""
    if not value:
        return None
    context = {name: value.get(name) for name in CONTEXT_FIELDS} if isinstance(value, dict) else {}
    if (not context or not all(isinstance(item, str) and item for item in context.values())
            or not core.ROBOT_ID.fullmatch(context["robot_id"])):
        raise MtbfSyncError("mtbf_robot_required", "机器人连接信息不完整，请在设备连接中重新接入机器人")
    try:
        _local_url(context["station_url"])
    except ValueError:
        raise MtbfSyncError("mtbf_robot_required", "本机工作站地址无效，请重新启动上位机") from None
    return context


def _station(context, path, body, timeout):
    request = {"robot_id": context["robot_id"], "relay_url": context["relay_url"], **body}
    try:
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            response = client.post(_local_url(context["station_url"]) + path, headers=station_headers(context),
                                   json=request)
    except httpx.HTTPError:
        raise MtbfSyncError("mtbf_robot_unavailable", "本机工作站或机器人连接不可用，请重新连接机器人后同步") from None
    if response.status_code != 200:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        raise MtbfSyncError("mtbf_robot_unavailable", detail if isinstance(detail, str)
                            else f"机器人MTBF运行记录请求返回 HTTP {response.status_code}")
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise MtbfSyncError("mtbf_robot_unavailable", "本机工作站返回的MTBF运行记录格式无效")
    return result


def station_journal(context, body):
    return _station(context, "/api/v1/station/mtbf-journal", body, 30)


def station_runs(context, body):
    return _station(context, "/api/v1/station/mtbf-runs", body, 20)


def ensure(store):
    with store.lock:
        store.db.executescript(SCHEMA)


def save_events(store, events, *, on_robot=False, on_backend=False):
    """Keep unknown valid events and note where known ones are. Returns (new ids, conflicts).

    Nothing is overwritten: an invalid event, or one whose segment already has other robot,
    sample or action, is refused and reported instead.
    """
    added, conflicts, heads = [], [], {}
    with store.lock, store.db:
        for raw in events:
            try:
                event = core.validate(raw)
            except ValueError as exc:
                identifier = raw.get("event_id") if isinstance(raw, dict) else None
                conflicts.append({"event_id": identifier if isinstance(identifier, str) else None,
                                  "message": str(exc)})
                continue
            segment = event["segment_id"]
            if segment not in heads:
                row = store.db.execute("SELECT payload FROM mtbf_events WHERE segment_id=? LIMIT 1",
                                       (segment,)).fetchone()
                heads[segment] = json.loads(row[0]) if row else event
            if any(heads[segment][name] != event[name] for name in core.IDENTITY):
                conflicts.append({"event_id": event["event_id"],
                                  "message": "同一运行段的机器人、样品或动作与已有记录不一致"})
                continue
            known = store.db.execute("SELECT 1 FROM mtbf_events WHERE event_id=?", (event["event_id"],)).fetchone()
            store.db.execute(
                """INSERT INTO mtbf_events(event_id,segment_id,robot_id,plan_code,payload,on_robot,on_backend)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET
                on_robot=max(mtbf_events.on_robot,excluded.on_robot),
                on_backend=max(mtbf_events.on_backend,excluded.on_backend),
                backend_error=CASE WHEN excluded.on_backend=1 THEN '' ELSE mtbf_events.backend_error END""",
                (event["event_id"], segment, event["robot_id"], event["plan_code"],
                 core.canonical(event).decode("utf-8"), int(on_robot), int(on_backend)))
            if known is None:
                added.append(event["event_id"])
    return added, conflicts


def local_events(store, where="", args=()):
    with store.lock:
        rows = store.db.execute("SELECT payload FROM mtbf_events" + where, args).fetchall()
    return [json.loads(row[0]) for row in rows]


def mark(store, ids, column):
    if column not in {"on_robot", "on_backend"}:
        raise ValueError(column)
    extra = ",backend_error=''" if column == "on_backend" else ""
    with store.lock, store.db:
        store.db.executemany(f"UPDATE mtbf_events SET {column}=1{extra} WHERE event_id=?", [(i,) for i in ids])


def cursor(store, side, scope):
    """(journal file, position, id of the event just before the position) or (None, 0, "")."""
    with store.lock:
        row = store.db.execute("SELECT journal,position,tail FROM mtbf_cursors WHERE side=? AND scope=?",
                               (side, scope)).fetchone()
    return tuple(row) if row else (None, 0, "")


def remember_cursor(store, side, scope, journal, position, tail=""):
    with store.lock, store.db:
        store.db.execute("INSERT INTO mtbf_cursors VALUES(?,?,?,?,?,?) ON CONFLICT(side,scope) DO UPDATE SET "
                         "journal=excluded.journal,position=excluded.position,tail=excluded.tail,"
                         "checked_at=excluded.checked_at", (side, scope, journal, position, tail, _now()))


def remember_status(store, scope, side, state):
    with store.lock, store.db:
        store.db.execute("INSERT INTO mtbf_status VALUES(?,?,?,?) ON CONFLICT(scope,side) DO UPDATE SET "
                         "at=excluded.at,detail=excluded.detail",
                         (scope, side, _now(), json.dumps(state, ensure_ascii=False, default=str)))


def last_status(store, scope):
    with store.lock:
        rows = store.db.execute("SELECT side,at,detail FROM mtbf_status WHERE scope=?", (scope,)).fetchall()
    return {side: json.loads(detail) | {"at": at} for side, at, detail in rows}


def remember_plans(store, items):
    """The account's current sample plans replace the cached list (access may have changed)."""
    valid = [item for item in items if isinstance(item, dict) and isinstance(item.get("plan_code"), str)
             and core._text(item["plan_code"], core.TEXT_LIMITS["plan_code"], required=True)]
    with store.lock, store.db:
        store.db.execute("DELETE FROM mtbf_plans")
        store.db.executemany("INSERT OR REPLACE INTO mtbf_plans VALUES(?,?,?)", [
            (item["plan_code"], json.dumps(item, ensure_ascii=False), _now()) for item in valid])
    return valid


def cached_plans(store):
    with store.lock:
        rows = store.db.execute("SELECT payload FROM mtbf_plans ORDER BY plan_code").fetchall()
    return [json.loads(row[0]) for row in rows]


def _check_page(page, robot_id):
    if (page.get("robot_id") != robot_id or not isinstance(page.get("events"), list)
            or not all(isinstance(event, dict) for event in page["events"])
            or not isinstance(page.get("total"), int) or not isinstance(page.get("offset"), int)
            or not isinstance(page.get("journal"), str)):
        raise MtbfSyncError("mtbf_robot_unavailable", "机器人返回的MTBF运行日志身份或格式不匹配")
    return page


def sync_robot(store, context, *, exchange=None):
    """Union this desktop with the robot journal: read what is new, restore what the robot lacks."""
    exchange = exchange or station_journal
    ensure(store)
    robot_id = context["robot_id"]
    journal, position, tail = cursor(store, "robot", robot_id)
    # Read from the last known event again: if it is not there, the journal was replaced.
    overlap = 1 if position and tail else 0
    page = _check_page(exchange(context, {"op": "read", "offset": position - overlap, "limit": ROBOT_PAGE}),
                       robot_id)
    reset = journal is not None and (
        page["journal"] != journal or page["total"] < position
        or (overlap and (not page["events"] or page["events"][0].get("event_id") != tail)))
    if reset:
        # The journal is shorter or another file (reimage, new data partition): read it again from
        # the start and give it back every event this desktop has for the robot.
        with store.lock, store.db:
            store.db.execute("UPDATE mtbf_events SET on_robot=0 WHERE robot_id=?", (robot_id,))
        position = 0
        page = _check_page(exchange(context, {"op": "read", "offset": 0, "limit": ROBOT_PAGE}), robot_id)
    read, conflicts = [], []
    while True:
        if any(event.get("robot_id") != robot_id for event in page["events"]):
            raise MtbfSyncError("mtbf_robot_unavailable", "机器人运行日志包含其他机器人的事件，已停止同步")
        added, bad = save_events(store, page["events"], on_robot=True)
        read += added
        conflicts += bad
        position = page["offset"] + len(page["events"])
        if page["events"]:
            tail = str(page["events"][-1].get("event_id", ""))
        if not page["events"] or position >= page["total"]:
            break
        page = _check_page(exchange(context, {"op": "read", "offset": position, "limit": ROBOT_PAGE}), robot_id)
    remember_cursor(store, "robot", robot_id, page["journal"], position, tail if position else "")
    missing = local_events(store, " WHERE robot_id=? AND on_robot=0", (robot_id,))
    missing.sort(key=lambda event: (event["segment_id"], event["sequence"], event["event_id"]))
    for start in range(0, len(missing), BATCH):
        batch = missing[start:start + BATCH]
        answer = exchange(context, {"op": "append", "events": batch})
        confirmed = set(answer.get("confirmed") or ())
        if answer.get("robot_id") != robot_id or any(event["event_id"] not in confirmed for event in batch):
            raise MtbfSyncError("mtbf_robot_unconfirmed", "机器人尚未确认全部MTBF运行事件，等待下次同步重试")
        mark(store, [event["event_id"] for event in batch], "on_robot")
    return {"state": "synced", "read": len(read), "restored": len(missing), "journal_reset": reset,
            "conflicts": conflicts[:20], "conflict_count": len(conflicts)}


def robot_step(store, context, *, journal=None, runs=None):
    """Journal union and the observer's run list. Never raises: the state is shown to the executor."""
    runs = runs or station_runs
    listing = None
    try:
        state = sync_robot(store, context, exchange=journal)
        listing = runs(context, {"op": "list"})
        if not isinstance(listing.get("segments"), list):
            raise MtbfSyncError("mtbf_robot_unavailable", "机器人返回的MTBF运行段列表格式无效")
        state |= {"active_segment_id": listing.get("active_segment_id"),
                  "active_elapsed_seconds": listing.get("active_elapsed_seconds"),
                  "journal_error": str(listing.get("journal_error") or "")[:300],
                  "fault": str(listing.get("fault") or "")[:300]}
    except Exception as error:  # noqa: BLE001 - reported to the executor; local records stay usable
        state = {"state": "error", "message": str(getattr(error, "message", error))[:300]}
    remember_status(store, context["robot_id"], "robot", state)
    return state, listing


def start(context, *, plan_code, action, scene="", sn="", operator="", station="", runs=None):
    """Ask the observer to begin a run segment; its journal holds the ``started`` event."""
    run = {"segment_id": str(uuid.uuid4()), "robot_id": context["robot_id"], "source_kind": "ros2",
           "sn": (sn or "").strip()[:96], "plan_code": (plan_code or "").strip(), "action": action,
           "scene": (scene or "").strip(), "operator": (operator or "").strip()[:64],
           "station": (station or "").strip()[:100]}
    try:
        start_request(run)
    except ValueError as exc:
        raise MtbfSyncError("mtbf_run_invalid", str(exc)) from None
    return (runs or station_runs)(context, {"op": "start", "run": run})


def end(context, segment_id, reason="normal", *, runs=None):
    if reason not in ("normal", "interrupted"):
        raise MtbfSyncError("mtbf_run_invalid", "结束原因无效")
    try:
        identifier = str(UUID(str(segment_id)))
    except ValueError:
        raise MtbfSyncError("mtbf_run_invalid", "运行段编号无效") from None
    return (runs or station_runs)(context, {"op": "end", "segment_id": identifier, "reason": reason})


def sync_backend(store, client, *, robot_ids=(), plan_codes=(), upload=True):
    """Plans, events of the connected robot and selected sample, then every event not yet accepted."""
    ensure(store)
    plans = client.call("GET", BASE + "/plans")
    if not isinstance(plans, dict) or not isinstance(plans.get("items"), list):
        raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF计划样品格式无效")
    remember_plans(store, plans["items"])
    pulled, conflicts = 0, []
    scopes = [("platform-robot", "robot_id", value) for value in dict.fromkeys(robot_ids) if value]
    scopes += [("platform-plan", "plan_code", value) for value in dict.fromkeys(plan_codes) if value]
    for side, name, value in scopes:
        after = cursor(store, side, value)[1]
        while True:
            data = client.call("GET", BASE + "/events?" + urlencode({name: value, "after": after,
                                                                     "limit": PLATFORM_PAGE}))
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF运行事件格式无效")
            added, bad = save_events(store, data["items"], on_backend=True)
            pulled += len(added)
            conflicts += bad
            following = data.get("next_after")
            if following is None:
                break
            if not isinstance(following, int) or isinstance(following, bool) or following <= after:
                raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF运行事件分页无效")
            # Only a full page tells the cursor; the last page is read again next time (union).
            after = following
            remember_cursor(store, side, value, "", after)
    pushed, rejected = 0, []
    if upload:
        pending = local_events(store, " WHERE on_backend=0")
        pending.sort(key=lambda event: (event["segment_id"], event["sequence"], event["event_id"]))
        for start_at in range(0, len(pending), BATCH):
            batch = pending[start_at:start_at + BATCH]
            digest = hashlib.sha256("".join(sorted(event["event_id"] for event in batch)).encode()).hexdigest()
            answer = client.call("POST", BASE + "/events", payload={"events": batch}, key="mtbf-events-" + digest[:48])
            if not isinstance(answer, dict):
                raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF运行事件回执格式无效")
            sent = {event["event_id"] for event in batch}
            accepted = [i for i in (answer.get("accepted") or []) + (answer.get("duplicates") or []) if i in sent]
            mark(store, accepted, "on_backend")
            pushed += len(accepted)
            refused = [item for item in answer.get("rejected") or () if isinstance(item, dict)]
            with store.lock, store.db:
                store.db.executemany("UPDATE mtbf_events SET backend_error=? WHERE event_id=? AND on_backend=0", [
                    (str(item.get("code") or "rejected")[:64], item.get("event_id")) for item in refused])
            rejected += refused
    return {"state": "synced", "pulled": pulled, "pushed": pushed, "rejected": len(rejected),
            "rejected_items": rejected[:20], "conflicts": conflicts[:20], "conflict_count": len(conflicts)}


def _plan(store, plan_code):
    return next((item for item in cached_plans(store) if item.get("plan_code") == plan_code), None)


REJECTED = {
    "mtbf_plan_not_found": "平台没有该计划样品或当前账号无权访问，请核对计划编号",
    "asset_edit_required": "当前账号没有该计划样品的写入权限",
    "mtbf_integrity": "与平台已有运行段的机器人、样品或动作不一致",
    "mtbf_invalid_event": "事件格式不被平台接受",
}


def view(store, *, robot_id=None, plan_code=None, listing=None, now=None):
    """What the panel shows; reads only this desktop's records (no network)."""
    ensure(store)
    clauses, args = [], []
    if plan_code:
        clauses.append("plan_code=?")
        args.append(plan_code)
    if robot_id:
        clauses.append("robot_id=?")
        args.append(robot_id)
    events = local_events(store, " WHERE " + " OR ".join(clauses), tuple(args)) if clauses else []
    active = (listing or {}).get("active_segment_id")
    segments = core.project(events, now=now, active=[active] if active else ())
    sample = [segment for segment in segments if plan_code and segment["plan_code"] == plan_code]
    robot = [segment for segment in segments if robot_id and segment["robot_id"] == robot_id]
    plan = _plan(store, plan_code) if plan_code else None
    current = next((segment for segment in robot if segment["segment_id"] == active), None)
    if active and current is None:
        info = next((item for item in listing["segments"] if item.get("segment_id") == active), {})
        current = {"segment_id": active, "robot_id": robot_id, "plan_code": info.get("plan_code", ""),
                   "action": info.get("action"), "scene": info.get("scene", ""), "state": "running",
                   "state_label": core.STATE_LABELS["running"], "duration_seconds": 0.0, "key": None,
                   "fault_count": 0, "faults": []}
    if current is not None and active == current["segment_id"]:
        live = (listing or {}).get("active_elapsed_seconds")
        if isinstance(live, (int, float)) and not isinstance(live, bool):
            current = {**current, "duration_seconds": max(current["duration_seconds"], float(live))}
    elif current is None and listing is None:
        # Not connected: the newest segment of this robot that is not known to have ended.
        current = next((segment for segment in reversed(robot) if segment["state"] in {"running", "lost"}), None)
    shown = sample or robot
    latest = max(shown, key=lambda segment: (segment["last_at"], segment["segment_id"]), default=None)
    plan_hours = (plan or {}).get("plan_hours")
    task_hours = (plan or {}).get("plan_task_hours") or None
    with store.lock:
        unsent = store.db.execute("SELECT count(*) FROM mtbf_events WHERE on_backend=0").fetchone()[0]
        refused = store.db.execute("SELECT backend_error,count(*) FROM mtbf_events WHERE on_backend=0 "
                                   "AND backend_error!='' GROUP BY backend_error").fetchall()
        missing = store.db.execute("SELECT count(*) FROM mtbf_events WHERE robot_id=? AND on_robot=0",
                                   (robot_id or "",)).fetchone()[0]
    warnings = [f"运行段 {segment['segment_id'][:8]}（{core.ACTIONS[segment['action']]}）超过15分钟没有新记录，"
                "已标为失联；请连接该机器人同步核对" for segment in shown if segment["state"] == "lost"][-5:]
    warnings += [f"{count} 条运行事件平台未接收：{REJECTED.get(code, code)}" for code, count in refused]
    status = {**(last_status(store, robot_id) if robot_id else {}),
              **{key: value for key, value in last_status(store, "platform").items()}}
    for side in ("robot", "platform"):
        state = status.get(side) or {}
        if state.get("conflict_count"):
            warnings.append(f"{state['conflict_count']} 条运行事件与已有记录不一致，已拒绝；请保留各端记录并联系管理员")
    robot_state = status.get("robot") or {}
    if listing is not None and robot_state.get("journal_error"):
        warnings.append("机器人运行日志暂不可写：" + robot_state["journal_error"])
    return {
        "robot_id": robot_id, "plan_code": plan_code, "plan": plan, "plans": cached_plans(store),
        "progress": core.progress(sample, plan_task_hours=task_hours, plan_hours=plan_hours),
        "current": current, "latest": latest, "segments": list(reversed(shown))[:RECENT],
        "unsent": unsent, "not_on_robot": missing, "warnings": warnings, "last_sync": status,
        "connected": listing is not None,
    }