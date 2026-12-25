"""Local DH116S UI state. Never change an issued result or move its original time."""

import hashlib
import json
from datetime import datetime, timezone

from . import dexhand_proof as proof

SIDES = {"left": "左手", "right": "右手"}


def _get(store, key):
    with store.lock:
        row = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}


def _set(store, key, record):
    with store.lock, store.db:
        store.db.execute(
            "INSERT OR REPLACE INTO ledger_meta VALUES(?,?)", (key, json.dumps(record))
        )


def policy_for(store, sn):
    return _get(store, "hands:" + sn)


def cache_policy(store, sn, policy):
    if not isinstance(policy, dict) or any(
        not isinstance(policy.get(k), dict) for k in ("rules", "installations")
    ):
        raise ValueError("平台灵巧手策略格式异常")
    _set(store, "hands:" + sn, policy)


def remember_probe(store, sn, robot, side, record):
    device = record.get("device")
    if record.get("outcome") != "probe" or not proof.identity_ok(device, side):
        raise ValueError(record.get("issue") or "未得到完整的手部 SN 与固件版本")
    _set(
        store,
        "hand-seen:" + sn + ":" + side,
        dict(robot_id=robot, device=device, at=datetime.now(timezone.utc).isoformat()),
    )


def device_for(store, sn, side, robot):
    last = _get(store, "hand-seen:" + sn + ":" + side)
    return last.get("device") if last.get("robot_id") == robot else None


def eligible(store, sn, item, policy):
    side = item["side"]
    issue = proof.check_summary(policy, side, item["reason"])
    if issue:
        return issue
    device = device_for(store, sn, side, item["robot_id"])
    if device and device != item.get("device"):
        return "当前 SN 或固件与历史实测不符，需复测"
    return ""


def latest(store, sn):
    with store.lock:
        cid = sn + "#1"
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_cycles'").fetchone():
            from .ledger_sync import current_cycle

            cid = current_cycle(store, sn)[0]
        rows = {}
        for item in store.dexhand_history(sn):
            original = item.get("cycle_id", sn + "#1")
            if original.rsplit("#", 1)[-1] != cid.rsplit("#", 1)[-1]:
                continue
            key = item["side"]
            if (
                key in rows
                and rows[key]["ended_at"] == item["ended_at"]
                and rows[key]["id"] != item["id"]
            ):
                item = dict(item, verdict="待复核", reason="同次存在不同原件，请核对")
            rows[key] = item
        return rows


def read_raw(store, sn, item):
    with store.lock:
        entry = store.db.execute(
            """SELECT h.capture,c.sha256 FROM dexhand_checks h
            JOIN dexhand_capture_hashes c ON h.id=c.capture_id WHERE h.id=? AND h.sn=?""",
            (item["id"], sn),
        ).fetchone()
    if not entry or hashlib.sha256(entry[0].encode()).hexdigest() != entry[1]:
        raise ValueError("缺少匹配原件或原件散列异常，请重新同步")
    raw = json.loads(entry[0])
    if any(raw[k] != item[k] for k in ("side", "bus", "started_at", "ended_at")):
        raise ValueError("灵巧手原件与当前采集时间不符")
    return raw
