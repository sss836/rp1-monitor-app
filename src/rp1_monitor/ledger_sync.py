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
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx

from . import factory_ledger as core
from . import ledger_progress as progress
from .collector_runtime import board_rank
from .deploy_policy import station_headers
from .factory_bridge import BridgeError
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
    from . import reimage
    with store.lock:
        store.db.executescript(SCHEMA + reimage.SCHEMA)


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
            opened_at=CASE WHEN ledger_cycles.cycle_id=excluded.cycle_id
                THEN coalesce(excluded.opened_at,ledger_cycles.opened_at) ELSE excluded.opened_at END,
            checked_at=excluded.checked_at,
            last_receipt=CASE WHEN ledger_cycles.cycle_id<>excluded.cycle_id THEN excluded.last_receipt
                WHEN excluded.last_receipt IS NULL THEN ledger_cycles.last_receipt
                WHEN json_extract(ledger_cycles.last_receipt,'$.revision')>json_extract(excluded.last_receipt,'$.revision')
                THEN ledger_cycles.last_receipt ELSE excluded.last_receipt END""",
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


def _board_ref(entry):
    if entry["row_key"] in core.BOARD_GROUP and (rank := board_rank(entry["row"])):
        return [rank[1]]
    return []


def from_v1(entry, cycle_id):
    """A schema 1 robot entry as a measurement event. Pure: every desktop derives the same id."""
    row = entry["row"]
    origin = (row.get("station_id") or "robot-schema-1")[:120]
    return core.make_event(
        sn=row["sample_id"], cycle_id=cycle_id, row_key=entry["row_key"], kind="measurement",
        verdict=row["verdict"], hlc=[_ms(entry["observed_at"]), 0, "v1:" + origin], origin=origin,
        legacy_record_id=entry["record_id"], evidence=_board_ref(entry), summary={"entry": entry})


def _in_cycle(entry, opened_at):
    if opened_at is None:
        return True
    opening = core.utc_time(opened_at)
    if opening is None:
        raise ValueError("测试轮次缺少有效的开始时间")
    return _test_time(entry) >= opening


def _test_time(entry):
    stamp = core.entry_time(entry)
    if stamp is None:
        raise ValueError("测试记录缺少有效的带时区实测时间")
    return stamp


def record_entries(store, sn, entries, *, origin, operator, seen_ids=None):
    """Turn this desktop's newer row results (schema 1 entries) into events of the current cycle.

    Parents are the heads this desktop knows for the row, so a retest or a manual decision made
    here links only to known results. Independent retests are ordered by original test time.
    """
    from .motion_merge import matches_children, scoped_parent
    from .robot_result_sync import legacy_motor_id

    ensure(store)
    cycle_id, _, opened_at = current_cycle(store, sn)
    events = local_events(store, sn, cycle_id)
    known = {e["legacy_record_id"] for e in events if e["legacy_record_id"]}
    created = []
    # A scoped parent depends on both child decisions, even if the walk was measured earlier.
    for entry in sorted(entries, key=lambda e: (scoped_parent(e), _test_time(e), e["record_id"])):
        if entry["record_id"] in known or entry["row"].get("sample_id") != sn or not _in_cycle(entry, opened_at):
            continue
        states = core.project(events, cycle_id)
        row = entry["row"]
        if scoped_parent(entry) and not matches_children(entry, events, states):
            continue
        if entry["row_key"].split("/")[0] in {"SYS-009", "SYS-010", "SYS-011"}:
            with store.lock:
                stable = store.db.execute("SELECT value FROM ledger_meta WHERE key=?",
                    ("motion-history:" + cycle_id + ":" + entry["record_id"],)).fetchone()
            if stable and stable[0] in known:
                continue
        manual = row.get("source_kind") == "human"
        parents = core.head_ids(states[entry["row_key"]]) if entry["row_key"] in states else []
        legacy_id = legacy_motor_id(entry)
        if legacy_id and legacy_id in known:
            # Completing the same receipt is neither a retest nor a conflict decision.
            # Never revive a voided/superseded observation or supersede unrelated heads.
            parents = [e["event_id"] for e in events if e["event_id"] in parents
                       and e["legacy_record_id"] == legacy_id and e["verdict"] == row["verdict"]]
            if not parents:
                continue
        elif parents:
            heads = [e for e in events if e["event_id"] in parents]
            stamp = _test_time(entry)
            if any((prior := core.actual_time(e)) and prior > stamp for e in heads):
                continue
            # A hash-only pull proves identity, not the time of the test. Never
            # make it a parent just because it arrived before the local upload.
            parents = [e["event_id"] for e in heads if core.actual_time(e) is not None
                       and (seen_ids is None or e["event_id"] in seen_ids)]
        event = core.make_event(
            sn=sn, cycle_id=cycle_id, row_key=entry["row_key"], kind="manual" if manual else "measurement",
            verdict=row["verdict"], hlc=tick(store, origin, events),
            parents=parents,
            origin=origin, operator=(row.get("operator") or operator or origin)[:128] if manual else "",
            legacy_record_id=entry["record_id"], evidence=_board_ref(entry), summary={"entry": entry})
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


def hardware_mismatch(store, sn, robot, result):
    """A wiped archive must not erase this desk's last verified hardware binding."""
    header = result.get("header") or {}
    with store.lock:
        cached = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", ("controller:" + sn,)).fetchone()
    identities = (header, robot_archive(store, sn) or {}, json.loads(cached[0]) if cached else {})
    return any((x.get("robot_id") and x["robot_id"] != robot)
               or (x.get("hw_fingerprint") and x["hw_fingerprint"] != result.get("hw_fingerprint"))
               for x in identities)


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
    installed = result.get("installed_sn")
    if installed and installed != sn:
        raise LedgerSyncError("ledger_identity_stale", f"读取期间采集端 SN 已变为 {installed}，当前样品为 {sn}，请重新连接核对。")
    if header and header.get("sn") != sn:
        raise LedgerSyncError("ledger_identity_stale", f"机器人档案 SN 为 {header.get('sn')}，当前样品为 {sn}。"
                              "请按铭牌核对。可在本机历史中按原 SN 查看记录。")
    if hardware_mismatch(store, sn, robot_id, result):
        raise LedgerSyncError("ledger_identity_stale", "主控身份变化或缺失，已暂停回写。请登录量产平台，点击同步核对整机铭牌。")
    newer = max((core.parse_cycle(c)[1] for c in result.get("cycles", ()) if c.startswith(sn + "#")), default=0)
    if newer > core.parse_cycle(cycle_id)[1]:
        # Another desktop already tests a reopened cycle; learn its opening time from the platform first.
        _remember_archive(store, robot_id, sn, result)
        return {"state": "cycle_behind", "robot_cycle": core.cycle_id_for(sn, newer),
                "message": f"机器人上已有第 {newer} 轮测试记录，请先在本机同步平台后再继续"}
    # Merge board history before linking a newly captured run to known heads.
    board = [e for e in entries if _board_ref(e)]
    record_entries(store, sn, [e for e in entries if not _board_ref(e)], origin=origin, operator=operator)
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
    if board:
        record_entries(store, sn, board, origin=origin, operator=operator)
    on_robot = set(result["event_ids"])
    bare = {e["event_id"] for e in result["events"] if e.get("summary") is None and e.get("summary_sha256")}
    missing = [e for e in local_events(store, sn, cycle_id) if e["event_id"] not in on_robot
               or (e["event_id"] in bare and e["summary"] is not None)]
    for batch in _batches(missing):
        answer = exchange(context, {"op": "append", "sn": sn, "cycle_id": cycle_id,
                                    "expected_archive_id": header["archive_id"], "events": batch})
        confirmed = set(answer["event_ids"])
        if any(e["event_id"] not in confirmed for e in batch):
            raise ValueError("机器人尚未确认全部测试事件，等待重试")
        mark(store, [e["event_id"] for e in batch], "on_robot")
    from . import head_sync, wifi_sync

    state = {"state": "created" if created else "synced", "cycle_id": cycle_id, "archive_id": header["archive_id"],
             "imported": len(imported), "pushed": len(missing), "last_submission": header.get("last_submission")}
    try:
        state["wireless_count"] = wifi_sync.sync(store, context, sn, header["archive_id"],
                                                result.get("has_wireless"), exchange)
    except Exception:
        from .ledger_evidence import incident

        reason = "无线档案待同步，请更新并重启工位后台" if "has_wireless" not in result else "无线档案待同步，已保留本机记录"
        state["wireless_issue"] = incident(reason)
    try:
        state.update(head_sync.sync(store, context, sn, header["archive_id"],
                                    result.get("has_interactive_head"), exchange))
    except Exception:
        from .ledger_evidence import incident

        reason = ("请更新并重启工位后台，交互头记录待同步" if "has_interactive_head" not in result
                  else "交互头记录待同步，请核对 RK3588、SN 和机型，两端原件保留")
        state["head_issue"] = incident(reason)
    return state


def bind_robot(store, context, sn, *, origin, reset=False, exchange=station_ledger):
    """After the executor confirmed the SN (nameplate, platform lookup): create or reset the archive."""
    ensure(store)
    current = exchange(context, {"op": "read"})
    header = current.get("header")
    result = exchange(context, {"op": "bind", "sn": sn, "reset": reset or header is None,
                                "expected_archive_id": header["archive_id"] if header else None, "bound_by": origin})
    _remember_archive(store, context["robot_id"], sn, result)
    remember_status(store, sn, "robot", {"state": "bound", "archive_id": result["header"]["archive_id"]})
    return result


def complete_motor_copies(store, sn):
    """Restore only a full copy whose legacy encoding matches an existing motor head."""
    from .robot_result_sync import _entries, legacy_motor_id

    cid = current_cycle(store, sn)[0]
    events = [e for e in local_events(store, sn, cid) if e["row_key"] in ("SYS-003", "SYS-004")]
    states = core.project(events, cid)
    ids = {s["head"] for s in states.values() if s.get("head")}
    short = {e["legacy_record_id"] for e in events if e["event_id"] in ids and e["legacy_record_id"]
             and "摘要已截短" in str(e.get("summary"))}
    if not short:
        return []
    identity = store.report_identity(sn) or {}
    if identity.get("source_kind") != "ros2":
        return []
    entries = [entry for entry in _entries(store,sn,identity["robot_id"]) if legacy_motor_id(entry) in short]
    return record_entries(store,sn,entries,origin=origin_of(store),operator="",seen_ids=ids)


def download_interrupted(exc):
    """Only historical reads may fail independently of an authorized upload."""
    if isinstance(exc, BridgeError) and (exc.status in {401, 403, 409}
                                         or exc.code in {"cancelled", "forbidden", "login_required"}):
        return False
    return (isinstance(exc, OSError)
            or isinstance(exc, LedgerSyncError) and exc.code == "ledger_summary_unavailable"
            or isinstance(exc, BridgeError) and (
                exc.status in {404, 405, 500, 501, 502, 503, 504} or
                exc.code in {"network_error", "request_deadline_exceeded", "backup_missing", "backup_damaged"}))


def record_local(store, sn, *, seen_ids=None, client=None, pending_reads=None):
    """This desktop's latest row results become events even when the robot is not connected."""
    from .robot_result_sync import _entries

    with store.lock:
        row = store.db.execute("SELECT robot_id FROM robot_sample_binding WHERE sample_id=?", (sn,)).fetchone()
    if row is None:
        identity = store.report_identity(sn)
        if not identity or identity["source_kind"] != "ros2":
            return []
        row = (identity["robot_id"],)
    entries = _entries(store, sn, row[0], pending_uploads=pending_reads)
    if client and entries:
        cycle = current_cycle(store, sn)[0]
        events = local_events(store, sn, cycle)
        known = {e["legacy_record_id"] for e in events}
        comparing = {e["row_key"] for e in entries if e["record_id"] not in known}
        if "SYS-010" in comparing:
            comparing.update(("SYS-010/walking", "SYS-010/running"))
        missing = {e["event_id"] for e in events if e["row_key"] in comparing
                   and e["summary"] is None and e["summary_sha256"]}
        if missing:
            try:
                restore_summaries(store, client, sn, cycle, event_ids=missing)
                if pending_reads is not None and any(
                    e["event_id"] in missing and e["summary"] is None
                    for e in local_events(store, sn, cycle)
                ):
                    raise LedgerSyncError("ledger_summary_unavailable", "平台尚未提供比对所需摘要")
            except (BridgeError, OSError, LedgerSyncError) as exc:
                if pending_reads is None or not download_interrupted(exc):
                    raise
                # Preserve lineage. Only defer candidates whose parents cannot be compared.
                from .ledger_evidence import incident

                waiting = {e["row_key"] for e in local_events(store, sn, cycle)
                           if e["event_id"] in missing and e["summary"] is None}
                if any(k.startswith("SYS-010/") for k in waiting):
                    waiting.add("SYS-010")
                if waiting.intersection(core.BOARD_GROUP):
                    waiting.update(core.BOARD_GROUP)
                entries = [r for r in entries if r["row_key"] not in waiting]
                pending_reads.append(incident("历史摘要未取回，待比对 " + "、".join(sorted(waiting))))
    return record_entries(store, sn, entries, origin=origin_of(store), operator="", seen_ids=seen_ids)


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
    return station[:120] if station else store.desktop_origin


def robot_step(store, context, sn, entries, *, exchange=station_ledger):
    """Check the archive before any legacy write. Older runtimes may lack the ledger."""
    try:
        ensure(store)
        state = sync_robot(store, context, sn, entries, origin=origin_of(store), exchange=exchange)
        receipt = last_receipt(store, sn)
        if (state["state"] in {"synced", "created"} and receipt
                and receipt.get("cycle_id") == state["cycle_id"]
                and _newer_receipt(receipt, state.get("last_submission"))):
            if note_submission(context, receipt, exchange=exchange):
                state["noted_submission"] = receipt["revision"]
    except Exception as error:  # noqa: BLE001 - reported to the executor, schema 1 sync stays usable
        state = {"state": "error", "message": str(error)[:300]}
        if getattr(error, "code", None) == "ledger_identity_stale":
            from .ledger_evidence import incident

            state = {"state": "identity_conflict", "message": incident(error.message)}
    try:
        if state["state"] == "error":
            # A missing link does not resolve a previously observed identity conflict.
            previous = last_status(store, sn).get("robot", {})
            if previous.get("state") in {"identity_conflict", "needs_identity", "cycle_behind"}:
                state = {key: value for key, value in previous.items() if key != "at"}
        remember_status(store, sn, "robot", state)
    except Exception:  # noqa: BLE001
        pass
    return state


def _conflict_head(event):
    summary = event.get("summary") or {}
    entry = summary["entry"] if isinstance(summary.get("entry"), dict) else {}
    row = entry.get("row") or summary.get("row")
    row = row if isinstance(row, dict) else {}
    return {key: event[key] for key in ("event_id", "origin", "operator", "verdict", "hlc")} | {
        "observed_at": entry.get("observed_at") or "",
        "tested_at": stamp.isoformat() if (stamp := core.actual_time(event)) else "",
        "actual_result": str(row.get("actual_result") or ""),
        "notes": str(row.get("notes") or ""),
        "needs_summary": event.get("summary") is None and bool(event.get("summary_sha256")),
    }


def status(store, sn):
    """Local view: effective rows, readiness and what still has to reach the platform."""
    ensure(store)
    cycle_id, state, _ = current_cycle(store, sn)
    events = local_events(store, sn, cycle_id)
    items = catalog(store, sn)
    from . import board_review
    with store.lock:
        row = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", ("projection:" + cycle_id,)).fetchone()
        meta = json.loads(row[0]) if row else {}
        robot = meta.get("robot")
        states = core.project(events, cycle_id, robot=robot, strict=meta.get("contract") == 1)
        candidate = board_review.candidate(events, states)
        if candidate:
            verified = (meta.get("basis") == core.basis_digest(events, cycle_id)
                        and candidate["event_id"] in meta.get("reviewed", []))
            if not verified:
                tables = {t: [dict(r) for r in store.db.execute(f"SELECT * FROM {t} WHERE sn=?", (sn,))]
                          for t in ("board_assessments", "board_evidence", "report_edit_history",
                                    "report_source_history", "report_edits", "robot_result_cache")}
                verified = board_review.verified(core, candidate, states, tables, robot)
            if verified:
                states = core.project(events, cycle_id, reviewed=[candidate["event_id"]], robot=robot, strict=meta.get("contract") == 1)
    from . import desktop_hand_state, dexhand_proof
    hand_policy = desktop_hand_state.policy_for(store,sn) or meta.get("hand_policy") or {}
    hand_issues = []
    if model_of(store, sn) == "28轴":
        seen = {side: desktop_hand_state.device_for(store, sn, side, robot)
                for side in desktop_hand_state.SIDES} if robot else {}
        hand_issues = dexhand_proof.stale_hands(hand_policy, states, events, seen=seen)
    ready = core.readiness(items, states)
    lines, overall = core.report_lines(items, states)
    if hand_issues:
        ready["hard_blockers"].append(dict(row_key="SYS-013",name="灵巧手连接与动作",reason="、".join(hand_issues)))
        for line in lines:
            if line["row_key"]=="SYS-013":
                line.update(verdict="待复核",display="待复核",warning="、".join(hand_issues))
        overall = "部分功能待测试"
    with store.lock:
        unsent = store.db.execute("SELECT count(*) FROM ledger_events WHERE sample=? AND cycle_id=? AND on_backend=0",
                                  (sn, cycle_id)).fetchone()[0]
    by_id = {e["event_id"]: e for e in events}
    counts = Counter(e["row_key"] for e in events if e["kind"] != "void")
    # Include linked ancestors too. Older clients could link a re-upload to a newer test.
    needed = [e["event_id"] for e in events if (meta.get("contract") == 1 or counts[e["row_key"]] > 1) and e["kind"] != "void"
              and e["summary_sha256"] and e["summary"] is None]
    selected = {key: [s["head"], s["status"], s["verdict"], s.get("board_batch")] for key, s in states.items()}
    times = {key: stamp.isoformat() for key, s in states.items()
             if s["head"] and (stamp := core.actual_time(by_id[s["head"]]))}
    # Show conflicting subitems even when they are not stand-alone report rows.
    conflicts = []
    for block in core.readiness(items, states)["hard_blockers"]:
        heads = [by_id[key] for key in states[block["row_key"]]["frontier"]]
        if len({e["verdict"] for e in heads}) == 1 and any(e["event_id"] in needed for e in heads):
            continue  # Still blocked, awaiting original details instead of an operator decision.
        conflicts.append({**block, "heads": [_conflict_head(e) for e in heads]})
    for line in lines:
        head = by_id.get(line.get("head")) or {}
        summary = head.get("summary") or {}
        entry = summary.get("entry")
        row = entry.get("row") if isinstance(entry, dict) else summary.get("row")
        row = row if isinstance(row, dict) else {}
        line.update(has_summary=bool(summary), source_station=head.get("origin"),
                    source_kind=row.get("source_kind") if head.get("kind") == "measurement" else None,
                    tested_at=times.get(line["row_key"]), result_count=counts[line["row_key"]],
                    summary_hash=head.get("summary_sha256"), actual_result=str(row.get("actual_result") or ""))
    board_batch = states.get("SYS-001", {}).get("board_batch")
    return {"sn": sn, "cycle_id": cycle_id, "cycle_state": state, "model": model_of(store, sn),
            "board_batch": board_batch, "tested_at": times, "hand_policy": hand_policy, "hand_issues": hand_issues,
            "comparison_ids": needed, "selection_digest": core.sha256_hex(core.canonical(selected)),
            "last_receipt": last_receipt(store, sn), "conflicts": conflicts,
            "missing_summaries": sum(e["summary"] is None and bool(e["summary_sha256"]) for e in events),
            "event_count": len(events), "basis_digest": core.basis_digest(events, cycle_id), "unsent": unsent,
            "readiness": ready, "rows": lines, "overall_if_submitted": overall,
            "subitem_verdicts": {key: "未测试" if (key in core.BOARD_ROWS and board_batch
                                  and s.get("board_batch") != board_batch and s["status"] != "冲突")
                                  else s["verdict"] or s["status"] for key, s in states.items() if "/" in key},
            "warnings": [s for s in states.values() if s["warning"]], "last_sync": last_status(store, sn),
            "robot_archive": robot_archive(store, sn)}


def _invalid():
    return LedgerSyncError("ledger_reply_invalid", "平台回执与本次同步不一致，请保留本机记录并重新同步。")


def _newer_receipt(candidate, previous):
    """Refuse foreign, older and ambiguous pointers; never overwrite same-version conflicts."""
    if not previous:
        return True
    try:
        sn, n = core.parse_cycle(candidate["cycle_id"])
        other, before = core.parse_cycle(previous["cycle_id"])
        if sn != other:
            raise _invalid()
        left = n, int(candidate["revision"])
        right = before, int(previous["revision"])
        if left == right and candidate["report_id"] != previous["report_id"]:
            raise LedgerSyncError("ledger_report_conflict", "同一轮次和版本的报告编号不同，请核对平台回执")
        return left > right
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, LedgerSyncError):
            raise
        raise _invalid() from error


def read_inventory(client, sn):
    """Only reuse the exact event array. All mutable fields come from the current GET."""
    path = BASE + quote(sn, safe="") + "?summaries=false"
    scope = (getattr(client, "base_url", ""), getattr(client, "generation", None), sn)
    cached = getattr(client, "_ledger_inventory", None)
    enabled = os.getenv("RP1_LEDGER_DISABLE_INCREMENTAL") != "1"
    if not enabled or not cached or cached[0] != scope:
        cached = None
    if cached:
        path += f"&inventory_count={cached[3]}&inventory_digest={cached[1]}"
    remote = client.call("GET", path)
    progress.count("ledger_reads")
    if not isinstance(remote, dict):
        raise _invalid()
    token = remote.get("inventory_digest")
    if "inventory_prefix" in remote:
        prefix = remote["inventory_prefix"]
        if (not cached or type(prefix) is not int or prefix != cached[3] or not token
                or not isinstance(remote.get("events"), list)):
            raise _invalid()
        remote = dict(remote, events=json.loads(cached[2]) + remote["events"])
        progress.count("inventory_delta")
    if remote.get("inventory_unchanged"):
        if not cached or token != cached[1] or "events" in remote:
            raise _invalid()
        remote = dict(remote, events=json.loads(cached[2]))
        progress.count("inventory_hits")
    elif enabled and token is not None:
        if not isinstance(remote.get("events"), list):
            raise _invalid()
        raw = core.canonical(remote["events"])
        if token != core.sha256_hex(raw):
            raise _invalid()
        if hasattr(client, "__dict__"):
            client._ledger_inventory = (scope, token, raw, len(remote["events"]))
    return remote


def _pull(store, client, sn):
    remote = read_inventory(client, sn)
    if (not isinstance(remote, dict) or remote.get("sn") != sn
            or not isinstance(remote.get("cycle"), dict) or not isinstance(remote.get("events"), list)):
        raise _invalid()
    cycle = remote["cycle"]
    known_robot = (remote.get("identity") or {}).get("robot_id")
    local_robot = (store.report_identity(sn) or {}).get("robot_id")
    if known_robot and local_robot and local_robot != known_robot:
        raise LedgerSyncError("ledger_identity_stale", "该 SN 的本机机器人编号与平台不一致，已暂停合并。")
    cycle_id, n = cycle.get("cycle_id"), cycle.get("n")
    if (type(n) is not int or not 1 <= n <= 9999 or cycle_id != core.cycle_id_for(sn, n)
            or cycle.get("state") not in {"NEW", "OPEN", "SUBMITTED", "CLOSED"}):
        raise _invalid()
    events = core.merge(remote["events"])
    if (len(events) != len(remote["events"])
            or any(e["sn"] != sn or e["cycle_id"] != cycle_id for e in events.values())
            or type(remote.get("event_count")) is not int or remote["event_count"] != len(events)
            or remote.get("basis_digest")
            != core.basis_digest(events.values(), cycle_id)):
        raise _invalid()
    known_cycle = current_cycle(store, sn)[0]
    if core.parse_cycle(known_cycle)[1] > n:
        raise LedgerSyncError("ledger_cycle_stale", "平台轮次早于本机记录，请核对平台地址及备份恢复情况。")
    previous = last_receipt(store, sn)
    reports = remote.get("submissions", [])
    if not isinstance(reports, list):
        raise _invalid()
    latest = None
    for row in reports:
        if (not isinstance(row, dict) or row.get("cycle_id", cycle_id) != cycle_id or not row.get("report_id")
                or type(row.get("revision")) is not int or row["revision"] < 1):
            raise _invalid()
        candidate = {**row, "cycle_id": cycle_id}
        if _newer_receipt(candidate, latest):
            latest = candidate
    if latest:
        _newer_receipt(latest, previous)  # rejects same-version disagreement
    remember_cycle(store, sn, cycle_id, cycle["state"], cycle.get("opened_at") if n > 1 else None, latest)
    save_events(store, events.values(), on_backend=True)
    # Reconcile against the actual inventory, including a platform restored from an earlier backup.
    missing = set(remote.get("missing_summary_ids", []))
    if not missing.issubset(events):
        raise _invalid()
    absent = [e["event_id"] for e in local_events(store, sn, cycle_id)
              if e["event_id"] not in events or (e["event_id"] in missing and e["summary"] is not None)]
    if "hand_policy" in remote:
        from .desktop_hand_state import cache_policy
        cache_policy(store,sn,remote["hand_policy"])
    meta = dict(contract=remote.get("measurement_contract"), robot=(remote.get("identity") or {}).get("robot_id"),
                reimage=remote.get("installation_instance") or remote.get("reimage_instance"), reviewed=remote.get("verified_reviews", []),
                basis=remote.get("basis_digest"), hand_policy=remote.get("hand_policy") or {})
    with store.lock, store.db:
        store.db.execute("INSERT OR REPLACE INTO ledger_meta VALUES(?,?)",
                         ("projection:" + cycle_id, json.dumps(meta)))
        if (remote.get("identity") or {}).get("hw_fingerprint"):
            store.db.execute("INSERT OR REPLACE INTO ledger_meta VALUES(?,?)",
                             ("controller:" + sn, json.dumps({k: remote["identity"].get(k)
                                                             for k in ("robot_id","hw_fingerprint")})))
    with store.lock, store.db:
        store.db.executemany("UPDATE ledger_events SET on_backend=0 WHERE event_id=?", [(i,) for i in absent])
    model = remote.get("model")
    if model in ("24轴", "28轴"):
        with store.lock:
            explicit = store.db.execute("SELECT dof FROM sn_models WHERE sn=?", (sn,)).fetchone()
            if explicit is None:
                try:
                    store.set_model_dof(sn, int(model[:2]))
                except ValueError as error:
                    raise LedgerSyncError("ledger_model_mismatch", "平台机型与本机已有标定记录不一致，请核对 SN。") from error
            if model != model_of(store, sn):
                raise LedgerSyncError("ledger_model_mismatch", f"平台为 {model}，本机为 {model_of(store, sn)}，请核对机型。")
    return remote


def restore_summaries(store, client, sn, cycle_id, *, event_ids=None):
    """Explicitly restore verified summaries, never manufacture CSV, attachments or measured values."""
    if current_cycle(store, sn)[0] != cycle_id:
        raise LedgerSyncError("ledger_basis_stale", "测试轮次已变，请先同步台账。")
    wanted = [e["event_id"] for e in local_events(store, sn, cycle_id)
              if e["summary"] is None and e["summary_sha256"]
              and (event_ids is None or e["event_id"] in event_ids)]
    n = core.parse_cycle(cycle_id)[1]
    restored = 0
    for offset in range(0, len(wanted), 16):
        batch = wanted[offset:offset + 16]
        progress.stage("summaries", f"核实实测摘要 {offset+1}–{offset+len(batch)}/{len(wanted)}")
        progress.count("summary_requests")
        query = urlencode({"cycle": n, "summaries": "true", "summary_ids": batch}, doseq=True)
        reply = client.call("GET", BASE + quote(sn, safe="") + "?" + query)
        if reply.get("cycle_id") != cycle_id or not isinstance(reply.get("events"), list):
            raise LedgerSyncError("ledger_summary_unavailable", "平台未提供本轮摘要下载，请先核对平台版本。")
        items = list(core.merge(reply["events"]).values())
        if any(e["sn"] != sn or e["cycle_id"] != cycle_id or e["event_id"] not in batch for e in items):
            raise _invalid()
        save_events(store, items, on_backend=True)
        restored += sum(e["summary"] is not None for e in items)
    return restored


def restore_conflict_summaries(store, client, state):
    """Verify competing test times even when verdicts agree or a legacy link hides a retest."""
    if state.get("review_contract") != 1 or state["problems"] or state["cycle_state"] == "CLOSED":
        return state
    wanted = {head["event_id"] for item in state["conflicts"] for head in item["heads"]
              if head["needs_summary"]}
    wanted.update(state["comparison_ids"])
    if state.get("unified_submission_contract") == 1:
        wanted.update(r["head"] for r in state["rows"] if r["row_key"] in ("SYS-003", "SYS-004")
                      and r.get("head") and r.get("summary_hash") and not r.get("has_summary"))
    if not wanted:
        return state
    sn = state["sn"]
    restore_summaries(store, client, sn, state["cycle_id"], event_ids=wanted)
    refreshed = status(store, sn)
    if any(refreshed[key] != state[key] for key in ("cycle_id", "basis_digest", "model")):
        raise LedgerSyncError("ledger_basis_stale", "取回冲突摘要期间台账已变化，请重新同步。")
    if refreshed["comparison_ids"]:
        raise LedgerSyncError("ledger_summary_unavailable", "尚未取回全部复测时间，请重新同步后核对。")
    result = state | refreshed
    _wireless_review(store, result, result.get("wireless_robot"),
                     int(state.get("wireless_review", {}).get("enabled", False)))
    return result


def _bind_before_upload(store, client, sn, known, station_id):
    archive = robot_archive(store, sn)
    if not archive or not archive.get("archive_id"):
        return known
    for field in ("robot_id", "hw_fingerprint"):
        if known.get(field) and archive.get(field) and known[field] != archive[field]:
            raise LedgerSyncError("ledger_identity_stale", "机器人编号或主控身份与平台登记不一致，已暂停上传，请核对铭牌。")
    if known.get("hw_fingerprint") and not archive.get("hw_fingerprint"):
        raise LedgerSyncError("ledger_identity_stale", "未读取到已登记的主控身份，请重新连接并核对。")
    if core.identity_digest(known) == core.identity_digest(archive):
        return known
    answer = client.call("POST", BASE + quote(sn, safe="") + "/identity", payload={
        **archive, "expected_archive_id": known.get("archive_id"),
        **({"station_id": station_id} if station_id else {})})
    if not isinstance(answer, dict) or core.identity_digest(answer) != core.identity_digest(archive):
        raise _invalid()
    return answer


def _batches(events):
    # Keep the 18 rows of an assessment in one request even at a page boundary.
    # Later edits of that same assessment still obey the wire limits.
    groups = {}
    for event in events:
        if event["row_key"] in core.BOARD_GROUP and len(event["evidence"]) == 1:
            key = (event["cycle_id"], event["evidence"][0])
        else:
            key = event["event_id"]
        groups.setdefault(key, []).append(event)
    batch, size = [], 0
    limit = 4 * 1024**2 - 2048
    for group in groups.values():
        lengths = [len(json.dumps(e, ensure_ascii=False).encode()) + 2 for e in group]
        if batch and (len(batch) + len(group) > BATCH or size + sum(lengths) > limit):
            yield batch
            batch, size = [], 0
        for event, length in zip(group, lengths):
            if batch and (len(batch) == BATCH or size + length > limit):
                yield batch
                batch, size = [], 0
            batch.append(event)
            size += length
    if batch:
        yield batch


def _deferred_events(events):
    """A restored server may lack events cached only as hashes here.

    Leave those and their dependents pending. A complete, independent test can
    still be sent. Keep one board assessment together as in _batches.
    """
    deferred = {e["event_id"] for e in events if e["summary"] is None and e["summary_sha256"]}
    if not deferred:
        return deferred
    links = {}
    assessments = {}
    for e in events:
        for parent in e["parents"]:
            links.setdefault(parent, set()).add(e["event_id"])
        if e["row_key"] in core.BOARD_GROUP and len(e["evidence"]) == 1:
            assessments.setdefault(e["evidence"][0], set()).add(e["event_id"])
    for group in assessments.values():
        for uid in group:
            links.setdefault(uid, set()).update(group)
    queue = list(deferred)
    while queue:
        for uid in links.get(queue.pop(), ()):
            if uid not in deferred:
                deferred.add(uid)
                queue.append(uid)
    return deferred


def _wireless_candidates(store, state, robot):
    """Only the platform can match a second workstation's summaries to a remote RP002."""
    from .factory_board_profile import environment_of
    from .inspection import selected_rp002, wireless_records
    from .wifi_device import image_key

    sn = state["sn"]
    with store.lock:
        if not store.db.execute("SELECT 1 FROM wifi_tests WHERE sn=? UNION ALL "
                                "SELECT 1 FROM robot_wifi_cache WHERE sample=? LIMIT 1", (sn, sn)).fetchone():
            return [], "empty"
        identity = store.report_identity(sn) or {}
        if identity.get("source_kind") != "ros2" or robot and identity.get("robot_id") != robot:
            return [], "identity"
        cid, _, opened = current_cycle(store, sn)
        if cid != state["cycle_id"] or core.parse_cycle(cid)[1] > 1 and not opened:
            return [], "cycle"
        batch = state.get("board_batch")
        selected = selected_rp002(store.db, sn, batch) if batch else None
        if batch and not selected and cid == sn + "#1":
            for (source,) in store.db.execute(
                "SELECT source FROM sn_corrections WHERE target=? AND robot_id=?",
                (sn, identity["robot_id"]),
            ):
                selected = selected_rp002(store.db, source, batch)
                if selected:
                    break
        image = None
        if selected:
            try:
                image = image_key(environment_of(selected[0]))
            except ValueError:
                return [], "image"
        records = wireless_records(store.db, sn, identity["robot_id"], image=image)
        return records, "matched" if image else "pending"


def _wireless_review(store, state, robot, contract):
    from . import ledger_evidence

    enabled = type(contract) is int and contract == 1
    review_issues = []
    try:
        records, scope = _wireless_candidates(store, state, robot)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        # Keep the normal ledger usable, but never silently submit conflicting evidence.
        if enabled:
            review_issues.append("无线原件或机器人摘要校验失败，请核对原工位记录并重新同步。")
        records, scope = [], "invalid"
    counts = {code: sum(item["record"]["code"] == code for item in records)
              for code in ("SYS-014", "SYS-015")}
    latest = {}
    if scope == "matched":
        first = {}
        for item in records:
            row = item["record"]
            code = row["code"]
            stamp = core.utc_time(row["saved"])
            if code in first and first[code] == stamp:
                review_issues.append(code + " 多份不同无线原件实测时间相同，请核对或复测")
                latest[code] = "待复核"
            else:
                first.setdefault(code, stamp)
                latest.setdefault(code, row["verdict"])
    state["wireless_issues"] = list(dict.fromkeys(review_issues))
    state["problems"].extend(state["wireless_issues"])
    state["wireless_review"] = dict(enabled=enabled, scope=scope, counts=counts, latest=latest,
                                    summaries=sum(item["origin"] == "robot" for item in records),
                                    digest=ledger_evidence.digest(ledger_evidence.encode(records)))
    if not state.get("comparison_ids"):
        from . import reimage
        reimage.describe(store, state, records)
    if store.has_interactive_head(state["sn"]):
        from . import interactive_head

        snap = interactive_head.current(store, state["sn"])
        main = dict(latest)
        if scope == "pending":
            main.update({code: "有记录，待本轮 RP002 核验" for code, count in counts.items() if count})
        review = interactive_head.acceptance(snap, main)
        issues = review["issues"]
        if (snap["cycle_id"] != state["cycle_id"] or state.get("model") != "28轴"
                or (robot and snap["capture"] and snap["capture"]["robot_id"] != robot)):
            issues.append("本机机型、轮次或机器人与平台不符")
        if not enabled:
            issues.append("平台无线关联未启用")
        if state.get("reimage_blocker"):
            issues.append(state["reimage_blocker"])
        # An operator's "not applicable" must not waive an applicable 28-axis item.
        body_rows = {r["row_key"]: r for r in state["rows"] if r["applicable"]}
        body = interactive_head.combine(*(body_rows.get(key, {}).get("original") for key in interactive_head.BODY_CODES))
        if state.get("overall_if_submitted") != "通过" or body != "通过":
            issues.append("机身必测项未全部通过")
        review["status"] = interactive_head.combine(body, review["status"], "未完成" if issues else "通过")
        review["digest"] = ledger_evidence.digest(ledger_evidence.encode(
            [snap["cycle_id"], [r["id"] for r in snap["history"]], review["items"]]))
        state["head_gate"] = review
    return records


def supports_head_backup(state):
    """Only an explicit supported extension permits extra evidence tables."""
    contract = state.get("interactive_head_backup_contract")
    return type(contract) is int and contract == 1


def supports_head_report(state):
    contract = state.get("interactive_head_report_contract")
    return supports_head_backup(state) and type(contract) is int and contract == 1


def supports_head_checks(state):
    """An old head backup parser does not accept Wi-Fi, program output or separate axes."""
    contract = state.get("interactive_head_checks_contract")
    return supports_head_backup(state) and type(contract) is int and contract == 1


def review_basis(state):
    basis = {k: state[k] for k in ("sn", "cycle_id", "event_count", "basis_digest", "model",
                                    "catalog_digest", "identity_digest", "review_contract")}
    basis["selection_digest"] = state.get("selection_digest")
    if "head_gate" in state:
        basis["head_gate"] = state["head_gate"].copy()
    if supports_head_backup(state):
        basis["interactive_head_backup_contract"] = 1
    if supports_head_report(state):
        basis["interactive_head_report_contract"] = 1
    if "head_gate" in state and supports_head_checks(state):
        basis["interactive_head_checks_contract"] = 1
    if state.get("image_upgrade"):
        basis["image_upgrade"] = state["image_upgrade"]
    if (state.get("hand_policy") or {}).get("digest"):
        basis["hand_digest"] = state["hand_policy"]["digest"]
    if state.get("wireless_review", {}).get("enabled"):
        basis["wireless_review"] = state["wireless_review"].copy()
    return basis


def submit_decision(store, client, sn, owner, review, latest, decision):
    """Commit one displayed choice set. Never sign or submit a report here."""
    from . import ledger_evidence

    expected, backup = review["basis"], review["backup"]
    offer = latest.get("decision_review")
    with store.lock:
        changed = backup.get("tables_digest") != ledger_evidence.digest(
            ledger_evidence.encode(ledger_evidence.read_rows(store, sn)))
        current = status(store, sn)
    if (changed or not offer or latest.get("cycle_state") not in ("OPEN", "SUBMITTED")
            or not backup.get("complete") or backup.get("missing")
            or current["unsent"] or current["comparison_ids"]
            or offer != review.get("offer") or review_basis(latest) != expected
            or current["basis_digest"] != expected["basis_digest"]
            or current["selection_digest"] != offer["selection_digest"]
            or expected["sn"] != sn or expected["model"] != offer["model"]
            or decision.get("model") != offer["model"]):
        raise LedgerSyncError("ledger_basis_stale", "判定期间本轮记录或原件已变化，请重新同步并核对。")
    body = {k: expected[k] for k in ("basis_digest", "identity_digest", "selection_digest")}
    body.update(backup_fingerprint=backup["fingerprint"], model=decision["model"],
                choices=decision["choices"], reason=decision["reason"].strip())
    _, n = core.parse_cycle(expected["cycle_id"])
    key = hashlib.sha256(core.canonical([owner, sn, n, body])).hexdigest()
    receipt = client.call("POST", f"{BASE}{quote(sn, safe='')}/cycles/{n}/decisions",
                          payload=body, key="ledger-decision-" + key[:48])
    if (not isinstance(receipt, dict) or receipt.get("sn") != sn
            or receipt.get("cycle_id") != expected["cycle_id"] or receipt.get("model") != expected["model"]
            or not isinstance(receipt.get("appended"), dict)
            or receipt["appended"].keys() != decision["choices"].keys()
            or not all(core.HEX64.fullmatch(str(i)) for i in receipt["appended"].values())):
        raise _invalid()
    return receipt


def sync_backend(store, client, sn, *, station_id=None, owner=None, upload=True, defer_comparison=False, reading_back=False):
    """Pull the selected SN, verify identity, then require positive confirmation for every batch."""
    ensure(store)
    destination = getattr(client, "base_url", "")
    if destination:
        with store.lock:
            site = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", ("site:" + sn,)).fetchone()
        if site and site[0] != destination:
            raise LedgerSyncError("ledger_site_changed", "该 SN 已同步到另一平台，请核对原连接地址，未转发本机记录。")
    awaiting = {e["event_id"] for e in local_events(store, sn, where=" AND on_backend=0 AND created_here=1")}
    uploaded_events = 0
    remote = _pull(store, client, sn)
    if owner and any(e["event_id"] in awaiting for e in remote["events"]):
        # A prior POST may have been accepted while its receipt was lost.
        store.lock_sn_domain(sn, "MFG", owner)
    cycle_id, state = remote["cycle"]["cycle_id"], remote["cycle"]["state"]
    problems = []
    deferred = set()
    pending_issues = []
    known = remote.get("identity") or {}
    if not isinstance(known, dict) or known.get("sn", sn) != sn:
        raise _invalid()
    if destination:
        with store.lock, store.db:
            store.db.execute("INSERT OR IGNORE INTO ledger_meta VALUES(?,?)", ("site:" + sn, destination))
    if state == "CLOSED":
        problems.append("该 SN 最近一轮测试已关闭，返修复测须由测试管理员在平台开启新轮次")
    elif last_status(store, sn).get("robot", {}).get("state") in {"identity_conflict", "needs_identity"}:
        problems.append("机器人档案缺失或 SN 冲突。仅拉取台账，请核对铭牌并重新绑定后补传。")
    elif reading_back:
        pass
    elif not upload:
        problems.append("当前版本只读取台账，升级后可补传本机记录。")
    else:
        previous = known
        known = _bind_before_upload(store, client, sn, known, station_id)
        if remote.get("measurement_contract") == 1 and core.identity_digest(known) != core.identity_digest(previous):
            remote = _pull(store, client, sn)
            if remote["cycle"]["cycle_id"] != cycle_id or core.identity_digest(remote.get("identity")) != core.identity_digest(known):
                raise LedgerSyncError("ledger_identity_stale", "平台轮次或档案已变化，请重新同步。")
        pending = local_events(store, sn, cycle_id, where=" AND on_backend=0")
        deferred = _deferred_events(pending)
        if deferred:
            pending = [e for e in pending if e["event_id"] not in deferred]
            pending_issues.append(f"平台缺少历史事件，{len(deferred)} 条待原工位补齐摘要后重试。")
            problems.extend(pending_issues)
        for batch in _batches(pending):
            ids = {e["event_id"] for e in batch}
            digest = hashlib.sha256("".join(sorted(ids)).encode()).hexdigest()
            body = {"events": batch, **({"station_id": station_id} if station_id else {})}
            if remote.get("review_contract") == 1:
                body["identity_digest"] = core.identity_digest(known)
            answer = client.call("POST", BASE + quote(sn, safe="") + "/events",
                                 payload=body, key="ledger-events-" + digest[:48])
            if (not isinstance(answer, dict) or answer.get("cycle_id") != cycle_id
                    or any(type(answer.get(k)) is not int or answer[k] < 0
                           for k in ("accepted", "duplicates", "event_count"))
                    or answer["accepted"] + answer["duplicates"] != len(ids)
                    or answer["event_count"] < len(ids) or not isinstance(answer.get("basis_digest"), str)
                    or not core.HEX64.fullmatch(answer["basis_digest"])):
                raise _invalid()
            # Read back the exact ids. A digest can also cover a concurrent station's events.
            uploaded_events += answer["accepted"]
            remote = _pull(store, client, sn)
            if remote["cycle"]["cycle_id"] != cycle_id or not ids.issubset(e["event_id"] for e in remote["events"]):
                raise _invalid()
            if owner:
                store.lock_sn_domain(sn, "MFG", owner)
            if core.identity_digest(remote.get("identity")) != core.identity_digest(known):
                raise LedgerSyncError("ledger_identity_stale", "同步时机器人档案已变化，请核对当前机器人后重试。")
            if remote["cycle"]["state"] == "CLOSED":
                problems.append("测试轮次已关闭，请先核对该轮记录。")
                break
    state = remote["cycle"]["state"]
    items = catalog(store, sn)
    result = status(store, sn) | {
        "backup_contract": remote.get("backup_contract"), "inspections": remote.get("inspections", []),
        "cycle_state": state, "problems": problems, "submissions": remote.get("submissions", []),
        "review_contract": remote.get("review_contract", 0),
        "unified_submission_contract": remote.get("unified_submission_contract"),
        "identity_digest": core.identity_digest(known),
        "catalog_digest": core.catalog_digest(model_of(store, sn), items)}
    result["measurement_contract"] = remote.get("measurement_contract")
    if supports_head_backup(remote):
        result["interactive_head_backup_contract"] = 1
    if supports_head_checks(remote):
        result["interactive_head_checks_contract"] = 1
    if supports_head_report(remote) and store.has_interactive_head(sn):
        result["interactive_head_report_contract"] = 1
    result["submission_preflight_contract"] = remote.get("submission_preflight_contract")
    result["controller_check_contract"] = remote.get("controller_check_contract")
    result["correction_contract"] = remote.get("correction_contract")
    result["corrected_sources"] = remote.get("corrected_sources", [])
    result["uploaded_events"] = uploaded_events
    result["deferred_ids"] = sorted(deferred)
    result["pending_issues"] = pending_issues
    result["identity"] = known
    result["reimage_instance"] = remote.get("installation_instance") or remote.get("reimage_instance")
    result["decision_review"] = remote.get("decision_review")
    result["decided_heads"] = remote.get("decided_heads", {})
    result["model_unresolved"] = (remote.get("unified_submission_contract") == 1
                                  and "model" in remote and not remote["model"] and bool(remote["event_count"]))
    result["wireless_robot"] = known.get("robot_id")
    _wireless_review(store, result, result["wireless_robot"], remote.get("wireless_report_contract"))
    if result["comparison_ids"] and not defer_comparison:
        return restore_conflict_summaries(store, client, result)
    return result


def local_review_issue(store, state):
    """A skipped local correction must not silently become the opposite verdict in a report."""
    from .factory_result_summary import motor_detail_issue, report_rows

    def older(row):
        latest = core.utc_time(state.get("tested_at", {}).get(row["row_key"]))
        local = row.get("_tested_at")
        return latest and local and local < latest

    sn = state["sn"]
    for row in state["rows"]:
        key = row["row_key"]
        if key not in ("SYS-003", "SYS-004") or not row["applicable"]:
            continue
        if row.get("head") and row.get("summary_hash") and not row.get("has_summary"):
            return f"{key} 当前电机回执尚未取回，请重新同步台账后核对。"
        if reason := motor_detail_issue(key, row.get("actual_result"), row["original"]):
            return reason
    effective = {r["row_key"]: r["original"] for r in state["rows"] if r["applicable"]}
    effective.update(state["subitem_verdicts"])
    decided = {line["row_key"] for line in state["rows"] if line.get("head")
               and state.get("decided_heads", {}).get(line["row_key"]) == line["head"]}
    with store.lock:
        opened = current_cycle(store, sn)[2]
        if not opened:
            # An old robot-only cache may not have produced a ledger event at this station.
            for key, payload in store.db.execute("SELECT row_key,payload FROM robot_result_cache "
                                                 "WHERE sn=? AND row_key IN ('SYS-003','SYS-004')", (sn,)):
                if not any(r["row_key"] == key and r.get("head") for r in state["rows"]):
                    row = json.loads(payload)["row"]
                    if reason := motor_detail_issue(key, row.get("actual_result"), row["verdict"]):
                        return reason
        edits = {row[0] for row in store.db.execute(
            "SELECT row_key,changed_at FROM report_edit_history WHERE sn=? AND origin='local_edit'", (sn,))
            if not opened or _ms(row[1]) >= _ms(opened)}
        if not edits and not store.db.execute(
                "SELECT 1 FROM board_assessments WHERE sn=? UNION ALL "
                "SELECT 1 FROM robot_result_cache WHERE sn=? AND row_key='SYS-001' LIMIT 1", (sn, sn)).fetchone():
            return
        rows = report_rows(store, sn, include_robot_inputs=True)
        parent = next((r for r in rows if r["row_key"] == "SYS-001"), {})
        if (parent.get("board_batch") and not older(parent)
                and (not opened or _ms(parent["board_assessed_at"]) >= _ms(opened))
                and (parent["board_batch"] != state.get("board_batch")
                     or ("SYS-001" not in decided and parent["verdict"] != effective.get("SYS-001"))
                     or any(r["verdict"] != effective.get(r["row_key"], "未测试") for r in rows
                            if r["row_key"] in core.BOARD_ROWS))):
            return "SYS-001 本机自检批次或结论与台账不同，请核对本轮时间、17 项明细并重新同步。"
        keys = [r["row_key"] for r in rows if r["row_key"] in edits - decided and r["edited"] and not older(r)
                and r["verdict"] != r["original_verdict"] and r["verdict"] != effective.get(r["row_key"])]
    if keys:
        return f"{'、'.join(keys)} 本机改判与本轮台账不同，请核对最新记录后再提交。"


def submission_issue(state, backup, *, final=True):
    if final and (review := state.get("head_gate")):
        if review["status"] != "通过":
            return "带交互头整机尚未满足通过条件。可同步台账和原件，请核对 " + "、".join(review["issues"])
        preflight = state.get("submission_preflight_contract")
        if (not supports_head_checks(state) or not supports_head_report(state)
                or type(preflight) is not int or preflight != 1):
            return "平台尚未支持新版交互头报告。可继续同步机身台账，交互头原件请核对本机和 RK3588 存档。"
        if backup and backup.get("complete") and (
                backup.get("head_scope") != "platform" or (backup.get("head_review") or {}).get("schema") != 2):
            return "当前备份缺少交互头新版实测原件，请重新同步台账。"
    if not all(type(state.get(k)) is int and state[k] == 1 for k in (
            "unified_submission_contract", "review_contract", "backup_contract")):
        return "量产平台尚未支持统一提交，请联系管理员升级。可继续同步台账，未生成报告。"
    if (not backup or backup.get("complete") is not True or backup.get("missing")
            or not core.HEX64.fullmatch(str(backup.get("fingerprint", "")))):
        return "原件备份未完成，请在原工位补齐原件并重新同步台账。"
    return ""


def _check_wireless_receipt(receipt, submission, *, matched=False, required=False):
    from .inspection import wireless_order

    if required and (not submission.get("wireless_records") or not submission.get("wireless_digest")):
        raise LedgerSyncError("ledger_basis_stale", "交互头机型缺少本轮主控无线实测，请同步后重新核对。")
    links = receipt.get("wireless_links")
    if (receipt.get("wireless_digest") != submission["wireless_digest"]
            or not isinstance(links, dict) or set(links) != {"SYS-014", "SYS-015"}):
        raise _invalid()
    sent = {item["record"]["measurement_id"]: item for item in submission["wireless_records"]}
    seen = set()
    for code, link in links.items():
        if not isinstance(link, dict):
            raise _invalid()
        if required and (link.get("verdict") != "通过" or not isinstance(link.get("measurement_id"), str)
                         or link["measurement_id"] not in sent):
            raise LedgerSyncError("ledger_reply_invalid", code + " 未关联到本次核对的主控无线通过记录，请取回最新原件重新同步。")
        if set(link) == {"reason"} and isinstance(link["reason"], str) and 0 < len(link["reason"].strip()) <= 120:
            continue
        key = link.get("measurement_id")
        if (not isinstance(key, str) or not core.HEX64.fullmatch(key) or key in seen or "reason" in link
                or link.get("verdict") not in ("通过", "不通过", "待复核", "未完成", "已中断")
                or not isinstance(link.get("saved"), str)):
            raise _invalid()
        try:
            _ms(link["saved"])
        except (ValueError, OverflowError):
            raise _invalid() from None
        seen.add(key)
        item = sent.get(key)
        if item:
            row = item["record"]
            if (link.get("origin") not in (item["origin"], "archive") or row["code"] != code
                    or any(row[k] != link[k] for k in ("saved", "verdict"))):
                raise _invalid()
            latest = next(candidate["record"] for candidate in submission["wireless_records"]
                          if candidate["record"]["code"] == code and candidate["record"]["image"] == row["image"])
            if latest["measurement_id"] != key:
                raise _invalid()
        else:
            if link.get("origin") != "archive":
                raise _invalid()
            for entry in submission["wireless_records"]:
                row = entry["record"]
                if row["code"] == code and (matched or row["image"] == link.get("image")):
                    if wireless_order(link) < wireless_order(row):
                        raise _invalid()


def _check_head_summary(reply, review, fingerprint):
    """Do not submit a missing/surprise appendix, or accept another snapshot's receipt."""
    if not review:
        if "head_summary" in reply:
            raise _invalid()
        return
    item = reply.get("head_summary")
    if (not isinstance(item, dict) or item.get("fingerprint") != fingerprint
            or not isinstance(item.get("sha256"), str) or not core.HEX64.fullmatch(item["sha256"])
            or type(item.get("schema")) is not int or type(item.get("count")) is not int
            or any(key not in item or item[key] != value for key, value in review.items())):
        raise LedgerSyncError("ledger_reply_invalid", "SYS-016 交互头回执与已核对的原件不同，请同步后核对报告。")
    return item


def _check_submission_plan(client, current, n, body, head_review=None):
    if current.get("submission_preflight_contract") != 1:
        return
    path = f"{BASE}{quote(current['sn'], safe='')}/cycles/{n}/submission-preflight"
    check = client.call("POST", path, payload=dict(body))
    if not isinstance(check, dict) or check.get("cycle_id") != current["cycle_id"]:
        raise _invalid()
    if check.get("state") == "SUBMITTED" and check.get("report_id"):
        # Recover the original receipt via the existing idempotent operation.
        return
    if (check.get("state") != "READY" or check.get("model") != current["model"]
            or check.get("overall") != current["overall_if_submitted"]
            or check.get("selection_digest") != current["selection_digest"]
            or any(check.get(key) != body[key] for key in ("basis_digest", "backup_fingerprint", "event_count"))
            or not isinstance(check.get("plan_digest"), str) or not core.HEX64.fullmatch(check["plan_digest"])):
        raise _invalid()
    verified = _check_head_summary(check, head_review, body["backup_fingerprint"])
    if head_review and head_review["schema"] == 2:
        # For the head model neither main-board wireless test is optional. Verify
        # both associations before a report/notification can be created.
        _check_wireless_receipt(check, body, matched=True, required=True)
    body["plan_digest"] = check["plan_digest"]
    return verified


def final_submit(store, client, sn, *, acknowledged, note="", station_id=None, tester=None, uploader=None,
                 backup=None, expected=None, owner=None):
    """Freeze only the exact version shown to the person, including model, catalog and identity."""
    current = sync_backend(store, client, sn, station_id=station_id, owner=owner)
    if current["cycle_state"] == "CLOSED":
        raise LedgerSyncError("ledger_cycle_closed", current["problems"][0])
    if current.get("pending_issues"):
        raise LedgerSyncError("ledger_summary_unavailable", current["pending_issues"][0])
    if current.get("wireless_issues"):
        raise LedgerSyncError("ledger_submission_unavailable", current["wireless_issues"][0])
    if current["problems"]:
        raise LedgerSyncError("ledger_identity_stale", current["problems"][0])
    if current["unsent"]:
        raise LedgerSyncError("ledger_unsent", f"仍有 {current['unsent']} 条记录未上传平台，请联网后重试")
    current = restore_conflict_summaries(store, client, current)
    if current.get("hand_issues"):
        raise LedgerSyncError("hand_retest", "、".join(current["hand_issues"]))
    if current.get("reimage_blocker"):
        raise LedgerSyncError("ledger_reimage_required", current["reimage_blocker"])
    if expected is not None and review_basis(current) != expected:
        raise LedgerSyncError("ledger_basis_stale", "确认期间测试记录、无线关联、机型或机器人身份发生变化，请同步后重新确认。")
    if current["readiness"]["hard_blockers"]:
        reasons = [x["reason"] for x in current["readiness"]["hard_blockers"]]
        raise LedgerSyncError("ledger_conflict", "台账结论冲突：" + "；".join(reasons))
    issue = local_review_issue(store, current)
    if issue:
        raise LedgerSyncError("ledger_basis_stale", issue)
    pending = {row["row_key"] for row in current["readiness"]["pending"]}
    if pending != set(acknowledged):
        raise LedgerSyncError("ledger_ack_mismatch", "待测试项目已变化，请重新确认")
    from . import ledger_evidence
    from .factory_bridge import valid_report_uploader

    if issue := submission_issue(current, backup):
        raise LedgerSyncError("ledger_submission_unavailable", issue)
    if not valid_report_uploader(tester) or not valid_report_uploader(uploader):
        raise LedgerSyncError("ledger_names_required", "请分别填写实际测试人和报告提交人的中文姓名。")
    wireless = {}
    with store.lock, store.db:
        store.db.execute("BEGIN")
        if not expected or backup.get("tables_digest") != ledger_evidence.digest(
                ledger_evidence.encode(ledger_evidence.read_rows(store, sn))):
            raise LedgerSyncError("ledger_basis_stale", "核对后实测原件已变化，请重新同步并确认。")
        if current["wireless_review"]["enabled"]:
            records = _wireless_review(store, current, current["wireless_robot"], 1)
            if current["problems"] or review_basis(current) != expected:
                raise LedgerSyncError("ledger_basis_stale", "无线记录已变化，请重新同步并确认。")
            wireless.update(wireless_records=records, wireless_digest=current["wireless_review"]["digest"])
    body = {"basis_digest": current["basis_digest"], "event_count": current["event_count"],
            "catalog_digest": current["catalog_digest"], "identity_digest": current["identity_digest"],
            "backup_fingerprint": backup["fingerprint"], "tester_name": tester.strip(),
            "report_uploader": uploader.strip(), "acknowledged_rows": sorted(acknowledged), "ack_note": note}
    if current.get("measurement_contract") == 1:
        body["selection_digest"] = current["selection_digest"]
    if (current.get("hand_policy") or {}).get("digest"):
        body["hand_digest"] = current["hand_policy"]["digest"]
    body.update(wireless)
    if station_id:
        body["station_id"] = station_id
    _, n = core.parse_cycle(current["cycle_id"])
    head_review = backup.get("head_review")
    if (supports_head_report(current) != bool(head_review)
            or (head_review and (current["model"] != "28轴" or backup.get("head_scope") != "platform"
                                 or head_review["cycle_id"] != current["cycle_id"]
                                 or current.get("submission_preflight_contract") != 1))):
        raise LedgerSyncError("ledger_basis_stale", "SYS-016 机型或报告范围已变化，请重新同步后核对。")
    head_plan = _check_submission_plan(client, current, n, body, head_review)
    if "plan_digest" in body:
        with store.lock, store.db:
            store.db.execute("BEGIN")
            if backup.get("tables_digest") != ledger_evidence.digest(
                    ledger_evidence.encode(ledger_evidence.read_rows(store, sn))):
                raise LedgerSyncError("ledger_basis_stale", "预检期间本机原件已变化，请重新同步。")
    key = hashlib.sha256(json.dumps([owner, sn, current["cycle_id"], body], ensure_ascii=False,
                                    sort_keys=True, allow_nan=False).encode()).hexdigest()
    receipt = client.call("POST", f"{BASE}{quote(sn, safe='')}/cycles/{n}/unified-submissions",
                          payload=body, key="ledger-unified-" + key[:48])
    if (not isinstance(receipt, dict) or receipt.get("cycle_id") != current["cycle_id"]
            or type(receipt.get("revision")) is not int or receipt["revision"] < 1
            or any(not isinstance(receipt.get(k), str) or not receipt[k].strip()
                   for k in ("report_id", "submission_id", "archive_id"))
            or any(receipt.get(k) != body[k] for k in ("basis_digest", "backup_fingerprint",
                                                        "tester_name", "report_uploader"))):
        raise _invalid()
    confirmed = _check_head_summary(receipt, head_review, body["backup_fingerprint"])
    if head_plan is not None and confirmed != head_plan:
        raise _invalid()
    lines = receipt.get("report_rows")
    expected_rows = {r["row_key"]: r for r in current["rows"]}
    if (receipt.get("overall") != current["overall_if_submitted"] or not isinstance(lines, list)
            or len(lines) != len(expected_rows)):
        raise _invalid()
    for line in lines:
        if not isinstance(line, dict) or not isinstance(line.get("row_key"), str):
            raise _invalid()
        checked = expected_rows.pop(line["row_key"], None)
        if checked is None or any(k not in line or line[k] != checked[k] for k in ("original", "display", "head")):
            raise _invalid()
    if wireless:
        _check_wireless_receipt(receipt, wireless, matched=current["wireless_review"]["scope"] == "matched",
                                required=bool(current.get("head_gate")))
    _newer_receipt(receipt, last_receipt(store, sn))
    remember_cycle(store, sn, current["cycle_id"], "SUBMITTED", receipt=receipt)
    if owner:
        store.lock_sn_domain(sn, "MFG", owner)
    return receipt


def note_submission(context, receipt, *, exchange=station_ledger):
    current = exchange(context, {"op": "read"})
    header = current.get("header")
    if not header or header["sn"] != core.parse_cycle(receipt["cycle_id"])[0]:
        return None
    if not _newer_receipt(receipt, header.get("last_submission")):
        return None
    return exchange(context, {"op": "note_submission", "expected_archive_id": header["archive_id"], "submission": {
        "cycle_id": receipt["cycle_id"], "revision": receipt["revision"], "overall": receipt["overall"],
        "report_id": receipt["report_id"], "submitted_at": receipt.get("submitted_at"),
        "station_id": receipt.get("station_id")}})


def local_archives(store, sn, owner, destination):
    """Candidates only. No implicit link between two different submissions sharing an SN."""
    from .upload_ledger import UploadLedger, private_db

    if not (store.directory / "upload-ledger.sqlite").is_file():
        return []
    ledger = UploadLedger(store.directory)
    with private_db(ledger.path) as db:
        return [dict(row) for row in db.execute(
            """SELECT archive_id,csv_sha256,source_id,status,submitted_at,trace_sha256,
                      evidence_sha256,task_key,last_error FROM upload_ledger
               WHERE sn=? AND account_id=? AND platform_url=? AND system='MFG' AND status!='superseded'
               ORDER BY submitted_at DESC,id DESC LIMIT 50""", (sn, owner, destination))]
