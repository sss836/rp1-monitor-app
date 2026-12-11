"""Three-way sync of the robot test ledger: this desktop, the robot archive and the platform.

Every end keeps the union of immutable events (``factory_ledger``). Nothing is overwritten,
so it does not matter which desktop connects to a robot or in which order ends come back
online. Rules for "which result counts" live in ``factory_ledger.project``; this module only
moves events and remembers what each end has confirmed.

- Robot: schema 2 archive written by the robot runtime (``collector_runtime._factory_ledger``).
  It also keeps the schema 1 "latest" view so desktops that predate schema 2 still read it;
  their schema 1 entries are imported here as measurement events (stable ids, so importing
  twice or on two desktops gives the same event).
- Platform: ``/api/v1/factory/robot-ledgers`` on the manufacturing service. Only its accepted
  final submission decides the report and the Feishu message.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

from . import factory_ledger as core
from .deploy_policy import station_headers
from .factory_client import _local_url

# Ledger tables are sync metadata, not test records: no column is called ``sn``, so the
# record-change triggers of ``local_records.initialize_index`` never mark samples dirty from here.
SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_events (
    event_id TEXT PRIMARY KEY, sample TEXT NOT NULL, cycle_id TEXT NOT NULL, row_key TEXT NOT NULL,
    payload TEXT NOT NULL, created_here INTEGER NOT NULL DEFAULT 0,
    on_backend INTEGER NOT NULL DEFAULT 0, on_robot INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ledger_events_cycle ON ledger_events(sample, cycle_id);
CREATE TRIGGER IF NOT EXISTS deploy_version_new AFTER INSERT ON ledger_events
WHEN NEW.row_key='SYS-001/deploy-version' AND json_extract(NEW.payload,'$.summary') IS NOT NULL
BEGIN
    INSERT INTO record_dirty VALUES(NEW.sample,strftime('%Y-%m-%dT%H:%M:%fZ','now'),1)
    ON CONFLICT(sn) DO UPDATE SET marked_at=excluded.marked_at,generation=generation+1;
END;
CREATE TRIGGER IF NOT EXISTS deploy_version_resolved AFTER UPDATE OF payload ON ledger_events
WHEN NEW.row_key='SYS-001/deploy-version' AND json_extract(NEW.payload,'$.summary') IS NOT NULL AND json_extract(OLD.payload,'$.summary') IS NULL
BEGIN
    INSERT INTO record_dirty VALUES(NEW.sample,strftime('%Y-%m-%dT%H:%M:%fZ','now'),1)
    ON CONFLICT(sn) DO UPDATE SET marked_at=excluded.marked_at,generation=generation+1;
END;
CREATE TABLE IF NOT EXISTS ledger_cycles (
    sample TEXT PRIMARY KEY, cycle_id TEXT NOT NULL, state TEXT NOT NULL, opened_at TEXT,
    checked_at TEXT NOT NULL, last_receipt TEXT);
CREATE TABLE IF NOT EXISTS ledger_clock (
    origin TEXT PRIMARY KEY, wall INTEGER NOT NULL, counter INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_robot_archive (
    robot_id TEXT PRIMARY KEY, sample TEXT, archive_id TEXT, os_instance_id TEXT, hw_fingerprint TEXT,
    checked_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_status (
    sample TEXT NOT NULL, side TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY(sample, side));
"""
BATCH = 256
BASE = "/api/v1/factory/robot-ledgers/"


class LedgerSyncError(ValueError):
    """A local reason the executor can act on; ``code`` is stable for the desktop UI."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _rules():
    raw = (Path(__file__).parent / "data/factory-report-rules.json").read_text(encoding="utf-8")
    return [(r["case_code"], r["test_name"]) for r in json.loads(raw)["rows"] if r["level"] == "项目"]


PROJECT_ROWS = _rules()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ms(stamp):
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("测试记录缺少时区")
    return int(value.timestamp() * 1000)


def ensure(store):
    with store.lock:
        store.db.executescript(SCHEMA)


def model_of(store, sn):
    try:
        dof = store.model_dof(sn)
    except (ValueError, KeyError):
        return None
    return f"{dof}轴" if dof in (24, 28) else None


def catalog(store, sn):
    return core.catalog_for(PROJECT_ROWS, model_of(store, sn))


def current_cycle(store, sn):
    with store.lock:
        row = store.db.execute("SELECT cycle_id,state,opened_at FROM ledger_cycles WHERE sample=?", (sn,)).fetchone()
    if row is None:
        return core.cycle_id_for(sn, 1), "NEW", None
    return row[0], row[1], row[2]


def last_receipt(store, sn):
    with store.lock:
        row = store.db.execute("SELECT last_receipt FROM ledger_cycles WHERE sample=?", (sn,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def remember_cycle(store, sn, cycle_id, state, opened_at=None, receipt=None):
    with store.lock, store.db:
        store.db.execute(
            """INSERT INTO ledger_cycles(sample,cycle_id,state,opened_at,checked_at,last_receipt) VALUES(?,?,?,?,?,?)
            ON CONFLICT(sample) DO UPDATE SET cycle_id=excluded.cycle_id,state=excluded.state,
            opened_at=coalesce(excluded.opened_at,ledger_cycles.opened_at),checked_at=excluded.checked_at,
            last_receipt=coalesce(excluded.last_receipt,ledger_cycles.last_receipt)""",
            (sn, cycle_id, state, opened_at, _now(), json.dumps(receipt, ensure_ascii=False) if receipt else None))


def local_events(store, sn, cycle_id=None, *, where=""):
    sql = "SELECT payload FROM ledger_events WHERE sample=?" + (" AND cycle_id=?" if cycle_id else "") + where
    args = (sn, cycle_id) if cycle_id else (sn,)
    with store.lock:
        return [json.loads(row[0]) for row in store.db.execute(sql, args)]


def save_events(store, events, *, on_backend=False, on_robot=False, created_here=False):
    """Insert unknown events; a copy with its summary replaces a stored copy without one."""
    events = list(core.merge(events).values())
    with store.lock, store.db:
        for event in events:
            payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
            store.db.execute(
                """INSERT INTO ledger_events(event_id,sample,cycle_id,row_key,payload,created_here,on_backend,on_robot)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET
                payload=CASE WHEN json_extract(ledger_events.payload,'$.summary') IS NULL
                             AND json_extract(excluded.payload,'$.summary') IS NOT NULL
                             THEN excluded.payload ELSE ledger_events.payload END,
                on_backend=max(ledger_events.on_backend,excluded.on_backend),
                on_robot=max(ledger_events.on_robot,excluded.on_robot)""",
                (event["event_id"], event["sn"], event["cycle_id"], event["row_key"], payload,
                 int(created_here), int(on_backend), int(on_robot)))
    return events


def mark(store, ids, column):
    if column not in {"on_backend", "on_robot"}:
        raise ValueError(column)
    with store.lock, store.db:
        store.db.executemany(f"UPDATE ledger_events SET {column}=1 WHERE event_id=?", [(i,) for i in ids])


def tick(store, origin, observed=()):
    """Hybrid logical clock persisted per origin, so causal successors always sort later."""
    latest = max(((e["hlc"][0], e["hlc"][1]) for e in observed), default=(0, 0))
    with store.lock, store.db:
        row = store.db.execute("SELECT wall,counter FROM ledger_clock WHERE origin=?", (origin,)).fetchone()
        last = max(tuple(row) if row else (0, 0), latest)
        wall = int(time.time() * 1000)
        value = (wall, 0) if wall > last[0] else (last[0], last[1] + 1)
        store.db.execute("INSERT INTO ledger_clock VALUES(?,?,?) ON CONFLICT(origin) DO UPDATE SET "
                         "wall=excluded.wall,counter=excluded.counter", (origin, *value))
    return [value[0], value[1], origin]


def from_v1(entry, cycle_id):
    """A schema 1 robot entry as a measurement event. Pure: every desktop derives the same id."""
    row = entry["row"]
    origin = (row.get("station_id") or "robot-schema-1")[:120]
    return core.make_event(
        sn=row["sample_id"], cycle_id=cycle_id, row_key=entry["row_key"], kind="measurement",
        verdict=row["verdict"], hlc=[_ms(entry["observed_at"]), 0, "v1:" + origin], origin=origin,
        legacy_record_id=entry["record_id"], summary={"entry": entry})


def _in_cycle(entry, opened_at):
    return opened_at is None or _ms(entry["observed_at"]) >= _ms(opened_at)


def record_entries(store, sn, entries, *, origin, operator):
    """Turn this desktop's newer row results (schema 1 entries) into events of the current cycle.

    Parents are the heads this desktop knows for the row, so a retest or a manual decision made
    here supersedes what it was based on; two desktops that never saw each other stay concurrent.
    """
    ensure(store)
    cycle_id, _, opened_at = current_cycle(store, sn)
    events = local_events(store, sn, cycle_id)
    known = {e["legacy_record_id"] for e in events if e["legacy_record_id"]}
    created = []
    for entry in sorted(entries, key=lambda e: (_ms(e["observed_at"]), e["record_id"])):
        if entry["record_id"] in known or entry["row"].get("sample_id") != sn or not _in_cycle(entry, opened_at):
            continue
        states = core.project(events, cycle_id)
        row = entry["row"]
        manual = row.get("source_kind") == "human"
        event = core.make_event(
            sn=sn, cycle_id=cycle_id, row_key=entry["row_key"], kind="manual" if manual else "measurement",
            verdict=row["verdict"], hlc=tick(store, origin, events),
            parents=core.head_ids(states[entry["row_key"]]) if entry["row_key"] in states else [],
            origin=origin, operator=(row.get("operator") or operator or origin)[:128] if manual else "",
            legacy_record_id=entry["record_id"], summary={"entry": entry})
        events.append(event)
        known.add(entry["record_id"])
        created.append(event)
    save_events(store, created, created_here=True)
    return created


def station_ledger(context, body):
    request = {"robot_id": context["robot_id"], "relay_url": context["relay_url"], **body}
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
        response = client.post(_local_url(context["station_url"]) + "/api/v1/station/factory-ledger",
                               headers=station_headers(context), json=request)
    if response.status_code != 200:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        raise ValueError(detail if isinstance(detail, str) else f"读取或写入机器人测试档案返回 HTTP {response.status_code}")
    return response.json()


def _remember_archive(store, robot_id, sn, result):
    header = result.get("header") or {}
    with store.lock, store.db:
        store.db.execute(
            """INSERT INTO ledger_robot_archive VALUES(?,?,?,?,?,?) ON CONFLICT(robot_id) DO UPDATE SET
            sample=excluded.sample,archive_id=excluded.archive_id,os_instance_id=excluded.os_instance_id,
            hw_fingerprint=excluded.hw_fingerprint,checked_at=excluded.checked_at""",
            (robot_id, sn, header.get("archive_id"), result.get("os_instance_id"), result.get("hw_fingerprint"), _now()))


def robot_archive(store, sn):
    with store.lock:
        row = store.db.execute(
            "SELECT robot_id,archive_id,os_instance_id,hw_fingerprint FROM ledger_robot_archive WHERE sample=? "
            "ORDER BY checked_at DESC LIMIT 1", (sn,)).fetchone()
    return dict(zip(("robot_id", "archive_id", "os_instance_id", "hw_fingerprint"), row)) if row else None


def sync_robot(store, context, sn, entries=(), *, origin, operator="", exchange=station_ledger):
    """Union this desktop's events with the robot archive; return what happened for the UI."""
    ensure(store)
    if not core.SN.fullmatch(sn):
        return {"state": "unsupported_sn",
                "message": "该 SN 含测试台账不支持的字符（仅字母、数字、-、_、.），本机仍按原方式同步最新结果"}
    robot_id = context["robot_id"]
    cycle_id, _, opened_at = current_cycle(store, sn)
    result = exchange(context, {"op": "read", "cycle_id": cycle_id})
    header = result.get("header")
    if header and header.get("sn") != sn:
        raise ValueError(f"机器人测试档案登记的 SN 为 {header.get('sn')}，与当前样品 {sn} 不同，请按铭牌核对")
    newer = max((core.parse_cycle(c)[1] for c in result.get("cycles", ()) if c.startswith(sn + "#")), default=0)
    if newer > core.parse_cycle(cycle_id)[1]:
        # Another desktop already tests a reopened cycle; learn its opening time from the platform first.
        _remember_archive(store, robot_id, sn, result)
        return {"state": "cycle_behind", "robot_cycle": core.cycle_id_for(sn, newer),
                "message": f"机器人上已有第 {newer} 轮测试记录，请先在本机同步平台后再继续"}
    record_entries(store, sn, entries, origin=origin, operator=operator)
    created = header is None  # first use, or the archive was lost (reimage) and is rebuilt now
    if header is None:
        if result.get("installed_sn") != sn:
            # Reimaged or never registered: the executor confirms the SN first (nameplate / platform lookup).
            return {"state": "needs_identity", "robot_id": robot_id, "hw_fingerprint": result.get("hw_fingerprint"),
                    "os_instance_id": result.get("os_instance_id")}
        result = exchange(context, {"op": "bind", "sn": sn, "expected_archive_id": None, "bound_by": origin,
                                    "cycle_id": cycle_id})
        header = result["header"]
    elif result.get("os_changed") or (result.get("hw_fingerprint") and header.get("hw_fingerprint") is None):
        # The archive survived a reimage (kept data partition); refresh the identity it records.
        result = exchange(context, {"op": "bind", "sn": sn, "expected_archive_id": header["archive_id"],
                                    "bound_by": origin, "cycle_id": cycle_id})
        header = result["header"]
    _remember_archive(store, robot_id, sn, result)
    save_events(store, [e for e in result["events"] if e["sn"] == sn], on_robot=True)
    known = {e["legacy_record_id"] for e in local_events(store, sn) if e["legacy_record_id"]}
    imported = [from_v1(entry, cycle_id) for entry in result.get("legacy_entries", ())
                if entry.get("record_id") not in known and entry.get("row", {}).get("sample_id") == sn
                and _in_cycle(entry, opened_at)]
    save_events(store, imported)
    on_robot = set(result["event_ids"])
    missing = [e for e in local_events(store, sn, cycle_id) if e["event_id"] not in on_robot]
    for start in range(0, len(missing), BATCH):
        batch = missing[start:start + BATCH]
        answer = exchange(context, {"op": "append", "sn": sn, "cycle_id": cycle_id,
                                    "expected_archive_id": header["archive_id"], "events": batch})
        confirmed = set(answer["event_ids"])
        if any(e["event_id"] not in confirmed for e in batch):
            raise ValueError("机器人尚未确认全部测试事件，等待重试")
        mark(store, [e["event_id"] for e in batch], "on_robot")
    return {"state": "created" if created else "synced", "cycle_id": cycle_id, "archive_id": header["archive_id"],
            "imported": len(imported), "pushed": len(missing), "last_submission": header.get("last_submission")}


def bind_robot(store, context, sn, *, origin, reset=False, exchange=station_ledger):
    """After the executor confirmed the SN (nameplate, platform lookup): create or reset the archive."""
    ensure(store)
    current = exchange(context, {"op": "read"})
    header = current.get("header")
    result = exchange(context, {"op": "bind", "sn": sn, "reset": reset or header is None,
                                "expected_archive_id": header["archive_id"] if header else None, "bound_by": origin})
    _remember_archive(store, context["robot_id"], sn, result)
    return result


def record_local(store, sn):
    """This desktop's latest row results become events even when the robot is not connected."""
    from .robot_result_sync import _entries

    with store.lock:
        row = store.db.execute("SELECT robot_id FROM robot_sample_binding WHERE sample_id=?", (sn,)).fetchone()
    if row is None:
        return []
    return record_entries(store, sn, _entries(store, sn, row[0]), origin=origin_of(store), operator="")


def remember_status(store, sn, side, state):
    with store.lock, store.db:
        store.db.execute("INSERT INTO ledger_status VALUES(?,?,?,?,?) ON CONFLICT(sample,side) DO UPDATE SET "
                         "at=excluded.at,state=excluded.state,detail=excluded.detail",
                         (sn, side, _now(), state.get("state", ""), json.dumps(state, ensure_ascii=False, default=str)))


def last_status(store, sn):
    with store.lock:
        rows = store.db.execute("SELECT side,at,detail FROM ledger_status WHERE sample=?", (sn,)).fetchall()
    return {side: json.loads(detail) | {"at": at} for side, at, detail in rows}


def origin_of(store):
    """The desktop's station id; without one, a random id kept for this installation."""
    station = store.report_settings().get("station_id")
    if station:
        return station[:120]
    ensure(store)
    with store.lock, store.db:
        store.db.execute("INSERT OR IGNORE INTO ledger_meta VALUES('origin',?)", ("desktop-" + uuid.uuid4().hex[:12],))
        return store.db.execute("SELECT value FROM ledger_meta WHERE key='origin'").fetchone()[0]


def robot_step(store, context, sn, entries, *, exchange=station_ledger):
    """Runs after every schema 1 robot sync. Never breaks it: older robot runtimes lack the ledger."""
    try:
        ensure(store)
        state = sync_robot(store, context, sn, entries, origin=origin_of(store), exchange=exchange)
        receipt = last_receipt(store, sn)
        if (state["state"] in {"synced", "created"} and receipt
                and (state.get("last_submission") or {}).get("report_id") != receipt["report_id"]):
            # Any desktop that connects later sees the last final submission without the platform.
            note_submission(context, receipt, exchange=exchange)
            state["noted_submission"] = receipt["revision"]
    except Exception as error:  # noqa: BLE001 - reported to the executor, schema 1 sync stays usable
        state = {"state": "error", "message": str(error)[:300]}
    try:
        remember_status(store, sn, "robot", state)
    except Exception:  # noqa: BLE001
        pass
    return state


def status(store, sn):
    """Local view: effective rows, readiness and what still has to reach the platform."""
    ensure(store)
    cycle_id, state, _ = current_cycle(store, sn)
    events = local_events(store, sn, cycle_id)
    items = catalog(store, sn)
    states = core.project(events, cycle_id)
    lines, overall = core.report_lines(items, states)
    with store.lock:
        unsent = store.db.execute("SELECT count(*) FROM ledger_events WHERE sample=? AND cycle_id=? AND on_backend=0",
                                  (sn, cycle_id)).fetchone()[0]
    return {"sn": sn, "cycle_id": cycle_id, "cycle_state": state, "model": model_of(store, sn),
            "event_count": len(events), "basis_digest": core.basis_digest(events, cycle_id), "unsent": unsent,
            "readiness": core.readiness(items, states), "rows": lines, "overall_if_submitted": overall,
            "warnings": [s for s in states.values() if s["warning"]], "last_sync": last_status(store, sn),
            "robot_archive": robot_archive(store, sn)}


def _pull(store, client, sn):
    remote = client.call("GET", BASE + quote(sn, safe="") + "?summaries=false")
    cycle = remote["cycle"]
    # Only a reopened cycle (n > 1) excludes results observed before it was opened.
    remember_cycle(store, sn, cycle["cycle_id"], cycle["state"], cycle.get("opened_at") if cycle.get("n", 1) > 1 else None)
    save_events(store, [e for e in remote["events"] if e["sn"] == sn], on_backend=True)
    return remote


def sync_backend(store, client, sn, *, station_id=None):
    """Pull the platform's events for the current cycle, push ours, align robot identity."""
    ensure(store)
    remote = _pull(store, client, sn)
    cycle_id, state = remote["cycle"]["cycle_id"], remote["cycle"]["state"]
    problems = []
    if state != "CLOSED":
        pending = local_events(store, sn, cycle_id, where=" AND on_backend=0")
        answer = None
        for start in range(0, len(pending), BATCH):
            batch = pending[start:start + BATCH]
            digest = hashlib.sha256("".join(sorted(e["event_id"] for e in batch)).encode()).hexdigest()
            answer = client.call("POST", BASE + quote(sn, safe="") + "/events",
                                 payload={"events": batch, **({"station_id": station_id} if station_id else {})},
                                 key="ledger-events-" + digest[:48])
            mark(store, [e["event_id"] for e in batch], "on_backend")
        local = local_events(store, sn, cycle_id)
        if answer and answer.get("basis_digest") != core.basis_digest(local, cycle_id):
            # Another desktop uploaded in between; take its events too so the basis matches.
            remote = _pull(store, client, sn)
    else:
        problems.append("该 SN 最近一轮测试已关闭；返修复测须由测试管理员在平台开启新轮次")
    archive = robot_archive(store, sn)
    known = remote.get("identity") or {}
    if archive and archive.get("archive_id") and (
            known.get("archive_id") != archive["archive_id"] or known.get("robot_id") != archive["robot_id"]
            or (archive.get("os_instance_id") and known.get("os_instance_id") != archive["os_instance_id"])):
        try:
            client.call("POST", BASE + quote(sn, safe="") + "/identity", payload={
                **archive, "expected_archive_id": known.get("archive_id"),
                **({"station_id": station_id} if station_id else {})})
        except Exception as error:  # noqa: BLE001 - surfaced to the executor, records still sync
            problems.append("机器人身份需人工确认：" + str(getattr(error, "message", error)))
    return status(store, sn) | {"cycle_state": state, "problems": problems, "submissions": remote.get("submissions", [])}


def final_submit(store, client, sn, *, acknowledged, note="", station_id=None, result_archive_id=None):
    """Executor said all testing is done and uploaded. Sync, then ask the platform to freeze it."""
    current = sync_backend(store, client, sn, station_id=station_id)
    if current["cycle_state"] == "CLOSED":
        raise LedgerSyncError("ledger_cycle_closed", current["problems"][0])
    if current["unsent"]:
        raise LedgerSyncError("ledger_unsent", f"仍有 {current['unsent']} 条记录未上传平台，请联网后重试")
    if current["readiness"]["hard_blockers"]:
        names = "、".join(x["row_key"] for x in current["readiness"]["hard_blockers"])
        raise LedgerSyncError("ledger_conflict", f"{names} 存在不同上位机互相未知的人工结论，请在本机重新确认该项结果后再提交")
    pending = {row["row_key"] for row in current["readiness"]["pending"]}
    if pending != set(acknowledged):
        raise LedgerSyncError("ledger_ack_mismatch", "待测试项目已变化，请重新确认")
    body = {"basis_digest": current["basis_digest"], "event_count": current["event_count"],
            "acknowledged_rows": sorted(acknowledged), "ack_note": note}
    if station_id:
        body["station_id"] = station_id
    if result_archive_id:  # optional link to an uploaded result CSV archive of the same SN
        body["archive_id"] = result_archive_id
    _, n = core.parse_cycle(current["cycle_id"])
    key = hashlib.sha256(json.dumps([sn, current["cycle_id"], body], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    receipt = client.call("POST", f"{BASE}{quote(sn, safe='')}/cycles/{n}/final-submissions",
                          payload=body, key="ledger-final-" + key[:48])
    remember_cycle(store, sn, current["cycle_id"], "SUBMITTED", receipt=receipt)
    return receipt


def note_submission(context, receipt, *, exchange=station_ledger):
    """Best effort: let any desktop that connects see the last submission without the platform."""
    current = exchange(context, {"op": "read"})
    header = current.get("header")
    if not header:
        return None
    return exchange(context, {"op": "note_submission", "expected_archive_id": header["archive_id"], "submission": {
        "cycle_id": receipt["cycle_id"], "revision": receipt["revision"], "overall": receipt["overall"],
        "report_id": receipt["report_id"], "submitted_at": receipt.get("submitted_at"),
        "station_id": receipt.get("station_id")}})
