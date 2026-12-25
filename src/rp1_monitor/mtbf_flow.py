"""Append-only observations and follow-up. Operational progress is not approval."""

import hashlib
import json
import logging
import math
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID

from . import mtbf_events as core
from . import mtbf_result as result
from . import mtbf_sync as sync
from .factory_bridge import BridgeError

BASE = sync.BASE
KEYS = ("robot_id", "plan_code", "sn", "segment_id")
CHUNK = 2 * 1024**2


def require(ok, message="登记与原段不符，请同步后核对"):
    if not ok:
        raise sync.MtbfSyncError("mtbf_workflow_invalid", message)


def owner(account):
    return sync.platform_scope(account) if account else ""


def segment(store, ident):
    events = sync.local_events(store, " WHERE segment_id=?", (ident,))
    require(events)
    row = core.project(events)[0]
    require(
        row["sn"]
        and row["source_kind"] == "ros2"
        and row["plan_code"] != result.DAILY
        and not row["issues"]
        and row["ended_at"]
        and row["complete_start"]
    )
    row["end_event"] = next(e["event_id"] for e in events if e["kind"] == "ended")
    return row


def history(store, ident, scope):
    with store.lock:
        rows = store.db.execute(
            """SELECT data, synced FROM mtbf_flow WHERE segment_id=?
            AND (owner=? OR (owner='' AND local=1)) ORDER BY rowid""",
            (ident, scope),
        ).fetchall()
    return [json.loads(data) | {"synced": bool(ok)} for data, ok in rows]


def state(items):
    status = "待登记"
    for item in items:
        kind, data = item["kind"], item["data"]
        if kind == "report":
            status = (
                ("待维修" if data.get("repair") else "待复测") if data["has_issue"] else "无问题"
            )
        elif kind == "repair":
            status = "待复测"
        elif kind == "retest":
            status = "复测通过" if data["passed"] else "待维修"
    return status


def retest_after(store, row, past):
    bounds = [row["ended_at"]]
    for item in past:
        if item["kind"] == "repair":
            bounds.append(item["at"])
        if item["kind"] == "retest":
            bounds.append(segment(store, item["data"]["test_id"])["ended_at"])
    return max(bounds, key=core.parse_at)


def validate(store, row, kind, data, past):
    require(isinstance(data, dict))
    if kind == "report":
        require(state(past) == "待登记" and result.validate(data) == data)
    elif kind == "piece":
        require(
            set(data)
            == {"policy", "task_id", "ordinal", "action", "actor", "station", "observed", "sha256"}
            and data["action"] in core.ACTIONS
            and core._text(data["actor"], 100, required=True)
            and core._text(data["observed"], 140)
            and core._text(data["station"], 120, required=True)
            and row.get("raw")
            and data["sha256"] == row["raw"]["sha256"]
            and core._text(data["policy"], 160, required=True)
            and str(UUID(data["task_id"])) == data["task_id"]
            and type(data["ordinal"]) is int
            and data["ordinal"] > 0
            and (
                (data["ordinal"] == 1 and row["segment_id"] == data["task_id"])
                or (
                    data["ordinal"] > 1
                    and row["scene"].startswith(f"@mtbf/{data['task_id']}/{data['ordinal']} ")
                )
            )
            and not any(i["kind"] == "piece" for i in past)
        )
    elif kind == "assign":
        require(
            set(data) == {"policy", "action"}
            and data["action"] in core.ACTIONS
            and core._text(data["policy"], 160, required=True)
            and data["policy"].strip()
        )
    elif kind in ("repair", "retest"):
        require(
            isinstance(data.get("note"), str) and data["note"].strip() and len(data["note"]) <= 2000
        )
        if kind == "repair":
            require(set(data) == {"note"} and state(past) == "待维修", "本故障不在待维修状态")
        else:
            require(
                state(past) == "待复测"
                and set(data) == {"note", "passed", "test_id", "test_end"}
                and type(data["passed"]) is bool,
                "请先完成维修登记",
            )
            test = segment(store, data["test_id"])
            used = [i["data"]["test_id"] for i in past if i["kind"] == "retest"]
            require(
                all(row[k] == test[k] for k in KEYS[:-1])
                and test["segment_id"] != row["segment_id"]
                and test["segment_id"] not in used
                and test["end_event"] == data["test_end"]
                and core.parse_at(test["started_at"])
                >= core.parse_at(retest_after(store, row, past))
                and core.measured_intervals([test])[0],
                "请选择同机同样品、维修及上段结束之后的有效新段，核对工位与机器人时间",
            )
            require(not data["passed"] or test["state"] == "normal", "中断或故障段不能登记复测通过")
    else:
        require(False, "未知的登记类型")


def record(store, row, scope, kind, data, actor, *, head=None, at=None, remote=None):
    past = history(store, row["segment_id"], scope)
    prev = past[-1]["event_id"] if past else ""
    require(head is None or prev == head, "故障记录有新版本，请同步核对后再操作")
    require(core._text(actor, 100, required=True) and actor.strip(), "请填写经办人")
    require(at is None or core.parse_at(at).tzinfo is not None)
    validate(store, row, kind, data, past)
    event = {k: row[k] for k in KEYS}
    event.update(
        kind=kind,
        data=data,
        previous=prev,
        actor=actor,
        at=at or sync._now(),
        end_event=row["end_event"],
    )
    event["event_id"] = core.compute_id(event)
    require(remote is None or remote == event, "研发平台返回的故障历史与本机不一致，未覆盖")
    store.db.execute(
        "INSERT INTO mtbf_flow VALUES(?,?,?,?,?,?)",
        (
            event["event_id"],
            row["segment_id"],
            scope,
            core.canonical(event).decode(),
            int(remote is None),
            int(remote is not None),
        ),
    )
    return event


def seed(store, ident, scope):
    # Legacy results retain the original timestamp and exact immutable end ID.
    answer = result.read(store, ident)
    part = store.db.execute("SELECT data FROM mtbf_parts WHERE segment_id=?", (ident,)).fetchone()
    if not answer and not part:
        return
    # A remote cache or another account must never reissue a local registration.
    if store.db.execute(
        "SELECT 1 FROM mtbf_flow WHERE segment_id=? AND local=1 AND owner NOT IN ('',?)",
        (ident, scope),
    ).fetchone():
        return
    row = segment(store, ident)
    past = {e["kind"]: e for e in history(store, ident, scope)}
    actor = row["operator"] or row["station"] or "原段未署名"
    if part and "piece" not in past:
        block = json.loads(part[0])
        if block["station"] == store.desktop_origin:
            record(store, row, scope, "piece", block, block["actor"], at=row["ended_at"])
    if (
        answer
        and not store.db.execute(
            "SELECT 1 FROM mtbf_versions WHERE owner=? AND segment_id=?", (scope, ident)
        ).fetchone()
    ):
        require(answer.pop("end_event") == row["end_event"])
        at = answer.pop("saved_at")
        if "report" in past:
            require(past["report"]["data"] == answer, "本机登记与研发台账不同，请核对原始记录")
        else:
            record(store, row, scope, "report", answer, actor, at=at)


def append(store, p, account):
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        row = segment(store, p["segment_id"])
        require(
            all(row[k] == p.get(k) for k in KEYS) and row["event_digest"] == p.get("event_digest")
        )
        scope = owner(account)
        require(p.get("kind") in ("assign", "repair", "retest"))
        seed(store, row["segment_id"], scope)
        if p.get("kind") == "retest":
            test_id = p["data"].get("test_id")
            require(test_id and segment(store, test_id)["end_event"] == p["data"].get("test_end"))
            test_history = history(store, test_id, scope)
            test = segment(store, test_id)
            require(
                test["action"] != "PENDING"
                or any(i["kind"] in ("piece", "assign") for i in test_history),
                "请先确认复测段的策略与动作",
            )
            if p["data"].get("passed"):
                require(
                    state(test_history) in ("待登记", "无问题")
                    and not (result.read(store, test_id) or {}).get("has_issue"),
                    "该复测段存在问题，不能判为通过",
                )
            require(
                all(
                    i["kind"] != "retest" or i["data"]["test_id"] != test_id
                    for i in history(store, row["segment_id"], scope)
                )
            )
        return record(
            store,
            row,
            scope,
            p.get("kind"),
            p.get("data"),
            p.get("actor"),
            head=p.get("previous", ""),
        )


def decorate(store, rows, account, plan, serial):
    scope = owner(account)
    assignments = {}
    with store.lock:
        stats = store.db.execute(
            "SELECT data FROM mtbf_stats WHERE owner=? AND plan_code=? AND serial=?",
            (scope, plan, serial),
        ).fetchone()
        for row in rows:
            if not row["ended_at"] or row["issues"] or row["source_kind"] != "ros2":
                continue
            ident = row["segment_id"]
            events = history(store, ident, scope)
            part = store.db.execute(
                "SELECT data FROM mtbf_parts WHERE segment_id=?", (ident,)
            ).fetchone()
            end = store.db.execute(
                "SELECT event_id FROM mtbf_events WHERE segment_id=? AND json_extract(payload,'$.kind')='ended'",
                (ident,),
            ).fetchone()
            if not end:
                continue
            row["end_event"] = end[0]
            if row["action"] == "PENDING" and row["scene"].startswith("@mtbf/"):
                row["scene"] = row["scene"].partition(" ")[2]
            if part:
                row["part"] = json.loads(part[0])
            for e in events:
                if e["kind"] == "assign":
                    assignments[ident] = e["data"]["action"]
                    row["action"] = assignments[ident]
                    row["policy"] = e["data"]["policy"]
                if e["kind"] == "piece":
                    row["part"] = e["data"]
                if e["kind"] == "report":
                    row["has_issue"] = e["data"]["has_issue"]
                    row["report"] = e["data"]
            if row.get("part") and "policy" not in row:
                row["policy"] = row["part"]["policy"]
                row["action"] = assignments[ident] = row["part"]["action"]
            row["workflow_state"] = state(events)
            if row["workflow_state"] == "待复测":
                row["retest_after"] = retest_after(store, row, events)
            row["previous"] = events[-1]["event_id"] if events else ""
            row["pending_flow"] = any(not e["synced"] for e in events)
        conflicts = []
        for (raw,) in store.db.execute(
            "SELECT data FROM mtbf_conflicts WHERE owner=? AND plan_code=? AND serial=? ORDER BY rowid",
            (scope, plan, serial),
        ):
            data = json.loads(raw)
            data["merge"] = _merge(data["local"][-1], data["remote"][-1])
            conflicts.append(data)
        summary = json.loads(stats[0]) if stats else None
        if summary and (conflicts or any(r.get("pending_flow") for r in rows)):
            summary.update(approved=False, mtbf=None)
    return {"assigned": assignments, "statistics": summary, "conflicts": conflicts}


def upload_copy(store, client, scope, row, path, budget):
    ident = row["segment_id"]
    raw = row["raw"]
    digest, size = raw["sha256"], raw["bytes"]
    if store.db.execute(
        "SELECT 1 FROM mtbf_backups WHERE owner=? AND segment_id=? AND digest=?",
        (scope, ident, digest),
    ).fetchone():
        return budget, True
    path = Path(path)
    require(
        path.name == f"{ident}.{digest[:12]}.sqlite"
        and path.is_file()
        and not path.is_symlink()
        and path.stat().st_size == size,
        "原件路径或长度不匹配，请重新取出原件",
    )
    url = BASE + "/evidence/" + ident
    meta = {"sha256": digest, "bytes": size, "end_event": row["end_event"]}
    reply = client.call("GET", url + "?" + urlencode(meta))

    def offset(r):
        require(
            isinstance(r, dict)
            and all(r.get(k) == v for k, v in meta.items())
            and type(r.get("offset")) is int
            and 0 <= r["offset"] <= size,
            "原件上传回执与清单不一致",
        )
        return r["offset"]

    pos = offset(reply)
    with path.open("rb") as source:
        source.seek(pos)
        while pos < size and budget:
            block = source.read(min(CHUNK, size - pos))
            require(block)
            sha = hashlib.sha256(block).hexdigest()
            reply = client.call(
                "POST",
                url + "/chunks?" + urlencode(dict(meta, offset=pos, chunk_sha256=sha)),
                body=block,
                key=f"mtbf-{ident}-{pos}-{sha[:20]}",
            )
            require(offset(reply) == pos + len(block), "原件分块回执异常，等待续传")
            pos += len(block)
            budget -= 1
    if pos == size:
        require(reply.get("verified") is True, "等待研发后台校验完整原件")
        with store.lock, store.db:
            store.db.execute(
                "INSERT OR IGNORE INTO mtbf_backups VALUES(?,?,?)", (scope, ident, digest)
            )
    return budget, pos == size


def statistics(value, plan, serial):
    require(
        isinstance(value, dict)
        and value.get("plan_code") == plan
        and value.get("sn") == serial
        and type(value.get("approved")) is bool
        and core._text(value.get("revision"), 96, required=True)
    )
    seconds = value.get("exposure_seconds")
    faults = value.get("failures")
    pending = value.get("pending")
    require(
        type(seconds) in (int, float)
        and math.isfinite(seconds)
        and seconds >= 0
        and all(type(n) is int and n >= 0 for n in (faults, pending))
        and (not faults or seconds > 0)
    )
    final = value["approved"] and not pending
    return {
        "approved": final,
        "revision": value["revision"],
        "hours": seconds / 3600,
        "failures": faults,
        "pending": pending,
        "mtbf": seconds / 3600 / faults if final and faults else None,
        "checked": sync._now(),
    }


def _fetch(client, plan, serial):
    groups = {}
    query = urlencode({"plan_code": plan, "sn": serial})
    after = 0
    while True:
        page = client.call("GET", BASE + "/workflow?" + query + "&after=" + str(after))
        require(isinstance(page, dict) and isinstance(page.get("items"), list))
        for item in page["items"]:
            require(isinstance(item, dict) and isinstance(item.get("segment_id"), str))
            groups.setdefault(item["segment_id"], []).append(item)
        nxt = page.get("next_after")
        if nxt is None:
            return groups, page.get("statistics")
        require(type(nxt) is int and nxt > after)
        after = nxt


def _check_chain(store, row, items):
    previous = ""
    for index, item in enumerate(items):
        require(
            isinstance(item, dict)
            and set(item)
            == {*KEYS, "end_event", "event_id", "kind", "data", "actor", "at", "previous"}
            and all(row[k] == item[k] for k in (*KEYS, "end_event"))
            and item["previous"] == previous
            and item["event_id"] == core.compute_id(item)
            and core._text(item["actor"], 100, required=True)
            and item["actor"].strip()
            and core.parse_at(item["at"]).tzinfo is not None
        )
        validate(store, row, item["kind"], item["data"], items[:index])
        previous = item["event_id"]


def _chain(store, ident, scope):
    return [
        {k: v for k, v in event.items() if k != "synced"} for event in history(store, ident, scope)
    ]


def _install(store, scope, ident, items, archive):
    # Called in a transaction. Preserve both chains before switching the local projection.
    store.db.execute(
        "INSERT OR IGNORE INTO mtbf_versions VALUES(?,?,?,?)",
        (scope, ident, core.compute_id(archive), core.canonical(archive).decode()),
    )
    store.db.execute("DELETE FROM mtbf_flow WHERE segment_id=? AND owner=?", (ident, scope))
    store.db.executemany(
        "INSERT INTO mtbf_flow VALUES(?,?,?,?,0,1)",
        [(e["event_id"], ident, scope, core.canonical(e).decode()) for e in items],
    )
    store.db.execute("DELETE FROM mtbf_conflicts WHERE owner=? AND segment_id=?", (scope, ident))


def _merge(local, remote):
    """Only combine compatible notes. Never infer a verdict from two different verdicts."""
    if local["kind"] != remote["kind"] or local["previous"] != remote["previous"]:
        return None
    left, right = local["data"], remote["data"]
    fields = {"repair": ["note"], "retest": ["note"], "report": ["phenomenon", "log"]}.get(
        local["kind"]
    )
    if not fields or not set(fields) <= left.keys() or left.keys() != right.keys():
        return None
    merged = dict(right)
    for key in left:
        if left[key] != right[key]:
            if key not in fields:
                return None
            value = "\n".join(filter(None, [right[key], left[key]]))
            if len(value) > (16000 if key == "log" else 2000):
                return None
            merged[key] = value
    return merged


def _reconcile(store, client, scope, plan, serial, ident, remote, upload):
    row = segment(store, ident)
    require((row["plan_code"], row["sn"]) == (plan, serial))
    _check_chain(store, row, remote)
    with store.lock, store.db:
        if upload:
            store.db.execute(
                "UPDATE mtbf_flow SET owner=? WHERE owner='' AND local=1 AND segment_id=?",
                (scope, ident),
            )
            seed(store, ident, scope)
        local = _chain(store, ident, scope)
        shared = 0
        for left, right in zip(local, remote):
            if left != right:
                break
            shared += 1
        store.db.executemany(
            "UPDATE mtbf_flow SET synced=1 WHERE owner=? AND id=?",
            [(scope, e["event_id"]) for e in local[:shared]],
        )
        if shared == len(local) or shared == len(remote):
            for e in remote[shared:]:
                store.db.execute(
                    "INSERT INTO mtbf_flow VALUES(?,?,?,?,0,1)",
                    (e["event_id"], ident, scope, core.canonical(e).decode()),
                )
            if remote or not local:
                store.db.execute(
                    "DELETE FROM mtbf_conflicts WHERE owner=? AND segment_id=?", (scope, ident)
                )
            return True
        if not upload:
            return False
        # An acknowledged branch may only be replaced by an explicit server decision.
        payload = {k: row[k] for k in (*KEYS, "end_event")}
        payload.update(
            local=local,
            remote=remote,
            local_head=local[-1]["event_id"],
            remote_head=remote[-1]["event_id"],
        )
        conflict = core.compute_id(payload)
        payload["conflict_id"] = conflict
        store.db.execute(
            "INSERT OR REPLACE INTO mtbf_conflicts VALUES(?,?,?,?,?,?)",
            (scope, ident, plan, serial, conflict, core.canonical(payload).decode()),
        )
    answer = client.call(
        "POST", BASE + "/workflow/conflicts", payload=payload, key="conflict-" + conflict
    )
    require(answer.get("conflict_id") == conflict)
    if answer.get("superseded") is True:
        # An earlier explicit decision retired exactly our head. Never replay it.
        require(
            answer.get("remote_head") == payload["remote_head"]
            and answer.get("local_head") == payload["local_head"]
        )
        with store.lock, store.db:
            require(_chain(store, ident, scope) == local)
            _install(store, scope, ident, remote, payload)
        return True
    return False


def resolve(store, client, account, p):
    scope = owner(account)
    ident = p["segment_id"]
    with store.lock:
        entry = store.db.execute(
            "SELECT data FROM mtbf_conflicts WHERE owner=? AND segment_id=? AND id=?",
            (scope, ident, p["conflict_id"]),
        ).fetchone()
        require(entry, "冲突记录已更新，请重新同步后再决定")
        data = json.loads(entry[0])
        require(_chain(store, ident, scope) == data["local"])
    row = segment(store, ident)
    require(all(row[k] == p.get(k) == data[k] for k in (*KEYS, "end_event")))
    plan = sync._plan(store, row["plan_code"], account=account)
    require(plan and plan.get("serial_number") == row["sn"] and plan.get("editable") is True)
    body = {k: data[k] for k in (*KEYS, "end_event", "conflict_id", "local_head", "remote_head")}
    decision = p.get("decision")
    require(
        decision in ("local", "remote", "merge")
        and core._text(p.get("reason"), 500, required=True)
        and p["reason"].strip()
    )
    body.update(decision=decision, reason=p["reason"])
    if decision == "merge":
        body["merged_data"] = _merge(data["local"][-1], data["remote"][-1])
        require(body["merged_data"] is not None)
    answer = client.call(
        "POST", BASE + "/workflow/resolve", payload=body, key="resolve-" + core.compute_id(body)
    )
    items = answer.get("items")
    require(answer.get("conflict_id") == data["conflict_id"] and isinstance(items, list) and items)
    _check_chain(store, row, items)
    if decision == "merge":
        require(
            items[:-1] == data["remote"][:-1]
            and items[-1]["kind"] == data["remote"][-1]["kind"]
            and items[-1]["data"] == body["merged_data"]
        )
    else:
        require(items == data[decision])
    with store.lock, store.db:
        require(
            _chain(store, ident, scope) == data["local"]
            and store.db.execute(
                "SELECT 1 FROM mtbf_conflicts WHERE owner=? AND id=?", (scope, data["conflict_id"])
            ).fetchone()
        )
        _install(store, scope, ident, items, dict(data, decision=body))
        store.db.execute(
            "DELETE FROM mtbf_stats WHERE owner=? AND plan_code=? AND serial=?",
            (scope, row["plan_code"], row["sn"]),
        )
    return {"resolved": ident}


def _issue(errors, ident, phase, error):
    from .logging_setup import new_incident

    if isinstance(error, BridgeError) and (
        error.status in (401, 403) or error.code in ("cancelled", "session_changed")
    ):
        raise error
    incident = new_incident()
    logging.getLogger("rp1.mtbf").warning(
        "mtbf.exchange.%s", phase, exc_info=True, extra={"incident": incident}
    )
    errors.append(f"{ident[:8]} {phase}待重试（{incident}）")


RECOVERABLE = (KeyError, AttributeError, ValueError, OSError, TypeError, OverflowError, BridgeError)


def exchange(store, client, plan, serial, account, upload, site, errors):
    scope = owner(account)
    pending = 0
    with store.lock:
        ids = store.db.execute(
            """SELECT DISTINCT e.segment_id FROM mtbf_events e
            WHERE e.plan_code=? AND json_extract(e.payload,'$.sn')=? AND json_extract(e.payload,'$.source_kind')='ros2'
            AND json_extract(e.payload,'$.kind')='ended' AND NOT EXISTS
            (SELECT 1 FROM mtbf_events x WHERE x.segment_id=e.segment_id AND x.on_backend=0)""",
            (plan, serial),
        ).fetchall()
    # An unavailable preflight must not prevent independent evidence uploads.
    groups = None
    try:
        groups, stats = _fetch(client, plan, serial)
    except RECOVERABLE as error:
        _issue(errors, plan, "核对", error)
    budget = 16
    dirty = False
    blocked = False
    for (ident,) in ids:
        with store.lock:
            enrolled = store.db.execute(
                "SELECT site,owner FROM mtbf_auto_segments WHERE segment_id=?", (ident,)
            ).fetchone()
            own_take = bool(enrolled and enrolled[1] in ("", scope) and enrolled[0] == site)
            # A new repair belongs to its author, not the operator who retrieved the raw data.
            own_entry = store.db.execute(
                "SELECT 1 FROM mtbf_flow WHERE owner=? AND segment_id=? AND local=1 AND synced=0",
                (scope, ident),
            ).fetchone()
            writable = upload and (not enrolled or own_take or bool(own_entry))
            copy = store.db.execute(
                """SELECT path,digest,bytes FROM mtbf_copies WHERE identifier=? AND kind='run'
                AND EXISTS(SELECT 1 FROM mtbf_parts WHERE segment_id=? AND json_extract(data,'$.station')=?
                   AND json_extract(data,'$.sha256')=mtbf_copies.digest)""",
                (ident, ident, store.desktop_origin),
            ).fetchone()
        if groups is not None:
            try:
                ready = _reconcile(
                    store, client, scope, plan, serial, ident, groups.get(ident, []), writable
                )
                if not ready:
                    blocked = True
                if ready and writable:
                    with store.lock:
                        todo = store.db.execute(
                            "SELECT data FROM mtbf_flow WHERE owner=? AND segment_id=? AND synced=0 AND local=1 ORDER BY rowid",
                            (scope, ident),
                        ).fetchall()
                    for (data,) in todo:
                        event = json.loads(data)
                        answer = client.call(
                            "POST",
                            BASE + "/workflow",
                            payload=event,
                            key="flow-" + event["event_id"],
                        )
                        require(
                            isinstance(answer, dict) and answer.get("accepted") == event["event_id"]
                        )
                        with store.lock, store.db:
                            store.db.execute(
                                "UPDATE mtbf_flow SET synced=1 WHERE id=? AND owner=?",
                                (event["event_id"], scope),
                            )
                        dirty = True
            except RECOVERABLE as error:
                _issue(errors, ident, "登记", error)
        if writable and own_take and copy:
            try:
                row = segment(store, ident)
                require(row["raw"] == {"sha256": copy[1], "bytes": copy[2]})
                before = budget
                budget, done = upload_copy(store, client, scope, row, copy[0], budget)
                dirty |= done and budget != before
                pending += int(not done)
            except RECOVERABLE as error:
                pending += 1
                _issue(errors, ident, "原件", error)
    if dirty:
        _, stats = _fetch(client, plan, serial)
    if groups is not None:
        summary = statistics(stats, plan, serial)
        if blocked or pending or errors:
            summary.update(approved=False, mtbf=None)
        with store.lock, store.db:
            store.db.execute(
                "INSERT OR REPLACE INTO mtbf_stats VALUES(?,?,?,?)",
                (scope, plan, serial, json.dumps(summary)),
            )
    return pending


def pending_scopes(store, site, account):
    if not site or not account or account.rsplit("/", 1)[0].rstrip("/") != site.rstrip("/"):
        return set()
    scope = owner(account)
    with store.lock:
        return set(
            map(
                tuple,
                store.db.execute(
                    """SELECT DISTINCT a.plan_code,a.serial FROM mtbf_auto_segments a
            WHERE a.site=? AND a.owner IN ('',?) AND (
              EXISTS (SELECT 1 FROM mtbf_flow f WHERE f.segment_id=a.segment_id AND f.synced=0 AND f.owner IN ('',?))
              OR EXISTS (SELECT 1 FROM mtbf_copies c JOIN mtbf_parts p ON p.segment_id=c.identifier
                WHERE c.identifier=a.segment_id AND c.kind='run' AND json_extract(p.data,'$.station')=?
                AND NOT EXISTS (SELECT 1 FROM mtbf_backups b WHERE b.owner=? AND b.segment_id=c.identifier AND b.digest=c.digest))
            )
            UNION SELECT json_extract(f.data,'$.plan_code'),json_extract(f.data,'$.sn')
              FROM mtbf_flow f WHERE f.local=1 AND f.synced=0 AND f.owner=?""",
                    (site, scope, scope, store.desktop_origin, scope, scope),
                ).fetchall(),
            )
        )
