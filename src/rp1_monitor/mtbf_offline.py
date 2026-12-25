"""Take an offline task only after every raw segment is durable on this station."""

import json
from uuid import UUID

from . import mtbf_auto, mtbf_flow, mtbf_result
from . import mtbf_events as core
from . import mtbf_sync as sync


def check(condition, message="任务或样品已变化，请重新连接并同步核对"):
    if not condition:
        raise sync.MtbfSyncError("mtbf_task_changed", message)


def inspect(listing, robot_id, sn):
    task = (listing or {}).get("offline_task")
    if not task:
        return None
    try:
        run = sync.start_request(task["run"])
        ids = task["ids"]
        check(
            isinstance(ids, list)
            and ids
            and len(ids) == len(set(ids))
            and ids[0] == run["segment_id"]
        )
        check(sn and (run["robot_id"], run["sn"], run["source_kind"]) == (robot_id, sn, "ros2"))
        check(
            run["plan_code"] != mtbf_result.DAILY
            and listing.get("active_segment_id") in (None, ids[-1])
        )
        segments = {row["segment_id"]: row for row in listing["segments"]}
        check(
            all(
                str(UUID(i)) == i
                and all(
                    segments[i][k] == run[k] for k in ("robot_id", "sn", "plan_code", "source_kind")
                )
                for i in ids
            )
        )
        check(
            len(task["policies"]) == len(ids) and all(core._text(p, 140) for p in task["policies"])
        )
        return task
    except (KeyError, AttributeError, TypeError, ValueError) as exc:
        raise sync.MtbfSyncError(
            "mtbf_task_invalid", "离线任务绑定或分段清单不一致，请核对实机和原件"
        ) from exc


def operate(store, context, p, site, account):
    task = inspect(sync.station_runs(context, {"op": "list"}), context["robot_id"], p["sn"])
    check(
        task
        and task["ids"][0] == p.get("task_id")
        and task["ids"][-1] == p.get("last_id")
        and task["run"]["plan_code"] == p.get("plan_code")
    )
    ids = task["ids"]

    def send(op, **extra):
        return sync.station_runs(
            context,
            {
                "op": "task",
                "segment_id": ids[0],
                "run": {
                    "op": op,
                    "robot_id": context["robot_id"],
                    "sn": p["sn"],
                    "plan_code": p["plan_code"],
                    "last_id": ids[-1],
                    **extra,
                },
            },
        )

    op = p.get("task_op")
    check(op in ("pause", "resume", "interrupt", "switch", "take"))
    if op == "switch":
        check(p.get("action") in core.ACTIONS)
        return {"run": send(op, action=p["action"])}
    if op != "take":
        result = send(op)
        return {"run": result} if op == "resume" else {}
    check(site, "请在已配置研发同步目标的工位取出，机器人继续记录")
    actor = p.get("actor")
    choices = p.get("choices")
    check(
        core._text(actor, 100, required=True)
        and actor.strip()
        and isinstance(choices, dict)
        and set(choices) == set(ids)
        and all(
            isinstance(c, dict)
            and c.get("action") in core.ACTIONS
            and core._text(c.get("policy"), 160, required=True)
            and c["policy"].strip()
            for c in choices.values()
        ),
        "请填写测试人，逐段确认策略和动作",
    )
    confirmed = {}
    send("prepare")
    prepared = sync.station_runs(context, {"op": "list"})
    check(
        inspect(prepared, context["robot_id"], p["sn"]) == task
        and not prepared.get("active_segment_id")
    )
    sync.sync_robot(store, context, restore_sn="")

    receipts = []
    for index, ident in enumerate(ids):
        events = sync.local_events(store, " WHERE segment_id=?", (ident,))
        check(events, "未收到完整记录，请重新同步，任务保留")
        row = core.project(events)[0]
        check(
            row["complete_start"]
            and row["ended_at"]
            and row["raw"]
            and not row["issues"]
            and all(
                row[k] == task["run"][k] for k in ("robot_id", "sn", "plan_code", "source_kind")
            ),
            "记录尚未封存或原件不全，未确认取出，请重新同步",
        )
        raw = row["raw"]
        request = dict(copy_kind="run", segment_id=ident, sha256=raw["sha256"], length=raw["bytes"])
        saved = sync.station_runs(context, {"op": "save", **request})
        sync.remember_copy(store, row["robot_id"], request, saved)
        confirmed[ident] = {
            "task_id": ids[0],
            "ordinal": index + 1,
            "observed": task["policies"][index],
            "policy": choices[ident]["policy"],
            "action": choices[ident]["action"],
            "actor": actor,
            "station": store.desktop_origin,
            "sha256": saved["sha256"],
        }
        receipts.append([ident, saved["sha256"], saved["bytes"]])
    with store.lock, store.db:
        store.db.executemany(
            "INSERT OR REPLACE INTO mtbf_taking VALUES(?,?,?,?,?)",
            [
                (i, context["robot_id"], site, mtbf_flow.owner(account), json.dumps(data))
                for i, data in confirmed.items()
            ],
        )
    ack = send("ack", receipts=receipts, confirmed=confirmed)
    check(
        ack.get("retrieved") == ids[0] and ack.get("receipts") == receipts,
        "取出回执未确认，请重连核对",
    )
    issues = recover(store, confirmed, context["robot_id"], p["sn"], site, account)
    check(not issues, "取出回执已写回，部分段待重连核对。" + " ".join(issues[:2]))
    return {"retrieved": len(ids), "last_piece": ids[-1]}


def recover(store, confirmed, robot_id, sn, site, account):
    """Receipts are read-only on later stations. Only the retrieving station enrolls uploads."""
    issues = []
    for ident, data in confirmed.items():
        try:
            _receipt(store, ident, data, robot_id, sn, site, account)
        except mtbf_flow.RECOVERABLE as exc:
            mtbf_flow._issue(issues, str(ident), "取出回执", exc)
    return issues


def _receipt(store, ident, data, robot_id, sn, site, account):
    with store.lock, store.db:
        check(str(UUID(ident)) == ident and isinstance(data, dict))
        events = sync.local_events(store, " WHERE robot_id=? AND segment_id=?", (robot_id, ident))
        if not events or events[0]["sn"] != sn:
            return
        row = mtbf_flow.segment(store, ident)
        mtbf_flow.validate(store, row, "piece", data, [])
        taking = store.db.execute(
            "SELECT site,owner,data FROM mtbf_taking WHERE segment_id=?", (ident,)
        ).fetchone()
        if taking and data["station"] == store.desktop_origin:
            check(json.loads(taking[2]) == data, "本次取出回执与本机确认内容不同")
        store.db.execute("INSERT OR IGNORE INTO mtbf_parts VALUES(?,?)", (ident, json.dumps(data)))
        check(
            json.loads(
                store.db.execute(
                    "SELECT data FROM mtbf_parts WHERE segment_id=?", (ident,)
                ).fetchone()[0]
            )
            == data,
            "机器人取出回执与本机不一致，原始版本均保留",
        )
        if data["station"] == store.desktop_origin:
            if taking:
                store.db.execute(
                    "INSERT OR IGNORE INTO mtbf_auto_segments VALUES(?,?,?,?,?,?)",
                    (ident, robot_id, sn, row["plan_code"], taking[0], taking[1]),
                )
                mtbf_flow.seed(store, ident, taking[1])
            elif not store.db.execute(
                "SELECT 1 FROM mtbf_auto_segments WHERE segment_id=?", (ident,)
            ).fetchone():
                mtbf_auto.enroll(store, row, site, account)
                mtbf_flow.seed(store, ident, mtbf_flow.owner(account))
        store.db.execute("DELETE FROM mtbf_taking WHERE segment_id=?", (ident,))
