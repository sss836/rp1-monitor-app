"""Merge wireless retest summaries over the authenticated robot ledger channel."""
import json

from . import wifi_archive
from .inspection import measurement
from .wifi_device import image_key


def _summary(row, sn, robot):
    if (row["sn"] != sn or row["robot_id"] != robot or row.get("source_kind") != "ros2"
            or row.get("simulated") or image_key(row["environment"]) != row["image"]):
        raise ValueError("无线原件与当前机器人、SN 或镜像不一致")
    result = dict(measurement(row, row["measurement_id"]), sn=sn, robot_id=robot, source_kind="ros2",
                  image=row["image"], report_id=row.get("report_id"))
    result["verdict"] = wifi_archive.verdict(result)
    result["sha256"] = wifi_archive.digest(result)
    return result


def sync(store, context, sn, archive_id, has_wireless, exchange):
    """Read before appending. Only cache confirmed copies, preserving the original saved time."""
    robot = context["robot_id"]
    if store.free_test:
        raise ValueError("自由测试不能同步无线档案")
    if has_wireless is None:
        raise ValueError("工位后台未支持无线档案，请更新并重启工位后台")
    with store.lock:
        store._check_identity(sn, robot, "ros2")
        history = store.wifi_history(sn)
    if not history and not has_wireless:
        return 0
    local = []
    for row in history:
        if row.get("robot_summary"):
            local.append({k: v for k, v in row.items() if k != "robot_summary"})
        else:
            local.append(_summary(row, sn, robot))
    known = wifi_archive.merge(sn, robot, local)

    def transfer(batch):
        reply = exchange(context, dict(op="wireless", sn=sn, expected_archive_id=archive_id, events=batch))
        if (reply.get("sn"), reply.get("robot_id"), reply.get("archive_id")) != (sn, robot, archive_id):
            raise ValueError("无线档案回执与当前机器人、SN 或档案编号不匹配")
        return wifi_archive.merge(sn, robot, reply["events"])

    remote = transfer([]) if has_wireless else {}
    missing = [r for key, r in known.items() if key not in remote]
    for i in range(0, len(missing), 256):
        remote = transfer(missing[i:i + 256])
    if any(remote.get(key) != value for key, value in known.items()):
        raise ValueError("机器人未确认全部无线测量，等待重试")
    with store.lock, store.db:
        store._check_identity(sn, robot, "ros2")
        store.db.executemany("INSERT OR IGNORE INTO robot_wifi_cache VALUES(?,?,?,?)",
                             [(sn, robot, key, json.dumps(row, ensure_ascii=False)) for key, row in remote.items()])
    return len(remote)
