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
        return "实物已更换或固件已变化"
    return ""


def _cycle(store, sn):
    with store.lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_cycles'").fetchone():
            return sn + "#1"
        from .ledger_sync import current_cycle

        return current_cycle(store, sn)[0]


def latest(store, sn):
    with store.lock:
        cid = _cycle(store, sn)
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


def verified_pair(store, sn, robot_id, items):
    """Both unedited originals must independently reproduce the mirrored hand results."""
    from .dexhand_test import evaluate
    from .factory_store import _json

    if len(items) != 2 or {item["side"] for item in items} != set(SIDES):
        return False
    policy = policy_for(store, sn)
    cid = _cycle(store, sn)
    for item in items:
        if (item["robot_id"] != robot_id or item["source_kind"] != "ros2"
                or item.get("cycle_id", sn + "#1") != cid or eligible(store, sn, item, policy)):
            return False
        with store.lock:
            original = store.db.execute(
                "SELECT robot_id, source_kind, side FROM dexhand_checks WHERE id=? AND sn=?",
                (item["id"], sn),
            ).fetchone()
        if not original or tuple(original) != (robot_id, "ros2", item["side"]):
            return False
        raw = read_raw(store, sn, item)
        verdict, reason = evaluate(raw)
        if raw.get("schema", 1) == 2:
            digest = hashlib.sha256(_json(raw).encode()).hexdigest()
            if (raw.get("test_id") != item["id"] or raw.get("cycle_id") != cid
                    or raw.get("device") != item.get("device") or raw.get("installation") != item.get("installation")
                    or digest != item.get("capture_sha256") or not proof.identity_ok(raw.get("device"), item["side"])):
                return False
            counts = proof.health_view(raw.get("health", {}))
            reason = (proof.description(raw, digest)
                      + f" 通信 {counts['successful']}/{counts['attempted']} · " + reason)
        elif raw.get("schema", 1) != 1 or item.get("schema", 1) != 1:
            return False
        if (verdict, reason) != (item["verdict"], item["reason"]):
            return False
    return True
