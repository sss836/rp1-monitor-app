"""Mirror immutable SYS-016 observations through the authenticated RK3588 archive."""
import hashlib

from . import head_archive, interactive_head, ledger_sync
from .factory_store import _json


def _signature(ids):
    # Each ID was verified against its complete content in the last exchange.
    return hashlib.sha256("".join(sorted(ids)).encode()).hexdigest()


def archive_status(store, sn):
    with store.lock:
        ids = [r[0] for r in store.db.execute("SELECT id FROM interactive_head_records WHERE sn=?", (sn,))]
        if not ids:
            return ""
        exists = store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_status'").fetchone()
        state = ledger_sync.last_status(store, sn).get("robot", {}) if exists else {}
        if (state.get("head_signature") == _signature(ids)
                and state.get("archive_id") == (ledger_sync.robot_archive(store, sn) or {}).get("archive_id")):
            return f"RK3588 已确认 {len(ids)} 条"
        return "RK3588 待同步"


def _local(store, sn, robot):
    if store.free_test or store.canonical_sn(sn) != sn:
        raise ValueError("请核对正式样品 SN 后再同步交互头档案")
    store._check_identity(sn, robot, "ros2")
    rows = store.db.execute("SELECT * FROM interactive_head_records WHERE sn=? ORDER BY observed_at,id", (sn,))
    data = [head_archive.pack(row) for row in rows]
    if data:
        interactive_head.validate_archive(store, sn)
    return head_archive.merge(sn, robot, data)


def sync(store, context, sn, archive_id, present, exchange):
    """Read first, append missing originals, import only a verified union. Never retimestamp."""
    robot = context["robot_id"]
    with store.lock:
        if not present and not store.db.execute(
                "SELECT 1 FROM interactive_head_records WHERE sn=? LIMIT 1", (sn,)).fetchone():
            return {}
        if type(present) is not bool or not archive_id:
            raise ValueError("工位后台未支持交互头档案，请更新并重启工位后台")
        known = _local(store, sn, robot)

    def transfer(batch):
        reply = exchange(context, dict(op="interactive_head", sn=sn, expected_archive_id=archive_id, events=batch))
        if (reply.get("sn"), reply.get("robot_id"), reply.get("archive_id")) != (sn, robot, archive_id):
            raise ValueError("交互头档案回执与当前 SN、机器人或档案编号不匹配")
        return head_archive.merge(sn, robot, reply["events"])

    remote = transfer([]) if present else {}
    if present and not remote:
        raise ValueError("主控未返回已登记的交互头档案")
    union = head_archive.merge(sn, robot, list(remote.values()), list(known.values()))
    # Put all capture records before notes referencing them, even across batch boundaries.
    missing = sorted((row for uid, row in known.items() if uid not in remote),
                     key=lambda row: "changes" in row["payload"])
    for start in range(0, len(missing), 256):
        remote = transfer(missing[start:start + 256])
    if any(remote.get(uid) != row for uid, row in union.items()):
        raise ValueError("RK3588 未确认全部交互头记录，请重试")

    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        if (ledger_sync.robot_archive(store, sn) or {}).get("archive_id") != archive_id:
            raise ValueError("同步时主控档案已切换")
        local = _local(store, sn, robot)
        head_archive.merge(sn, robot, list(local.values()), list(remote.values()))
        incoming = [row for uid, row in remote.items() if uid not in local]
        if incoming:
            store._set_model_dof_locked(sn, 28, True, robot)
            store.db.executemany("INSERT INTO interactive_head_records VALUES(?,?,?,?,?,?)",
                                 [(r["id"], sn, r["cycle_id"], robot, r["observed_at"], _json(r["payload"]))
                                  for r in incoming])
            interactive_head.validate_archive(store, sn)
    return {"head_count": len(remote), "head_imported": len(incoming), "head_signature": _signature(remote)}
