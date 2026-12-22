"""Wireless summaries shared by the desktop and the in-memory robot archive helper."""
import hashlib
import json
import math
import re
from datetime import datetime
from uuid import UUID

LINKS = {"gateway": "网关", "idle": "空载", "up": "上行", "down": "下行", "recovery": "停压后"}
STATES = {"已中断", "未完成", "有丢包", "待复核", "已测量"}
_METRICS = {"dhcp_ms", "connect_ms", "start_ms", "signal_pct", "freq_mhz", "channel"}
_FIELDS = {"sn", "robot_id", "source_kind", "image", "report_id", "measurement_id",
           "code", "saved", "status", "restored", "verdict", "sha256"}
_TOKEN = re.compile(r"[A-Za-z0-9_.+-]{1,128}")
MIN_REPLY_PERCENT = 95


def packet_counts(link):
    if not isinstance(link, dict):
        return None
    sent, received = link.get("sent"), link.get("received")
    if type(sent) is int and type(received) is int and sent > 0 and 0 <= received <= sent:
        return sent, received
    return None


def reply_percent(link):
    counts = packet_counts(link)
    return f"{counts[1] * 100 / counts[0]:.1f}%" if counts else "未知"


def verdict(row):
    """The measurement status stays intact, including any loss recorded by earlier releases."""
    if row.get("status") == "已中断":
        return "已中断"
    if row.get("error") or row.get("restored") is not True or row.get("status") == "未完成":
        return "未完成"
    if (row.get("status") not in ("已测量", "有丢包") or row.get("code") not in ("SYS-014", "SYS-015")
            or row.get("simulated") or row.get("source_kind", "ros2") != "ros2"):
        return "待复核"
    stages = ("gateway",) if row["code"] == "SYS-014" else ("idle", "up", "down", "recovery")
    counts = [packet_counts(row.get(key) or {}) for key in stages]
    if None in counts:
        return "待复核"
    return "通过" if all(received * 100 >= sent * MIN_REPLY_PERCENT for sent, received in counts) else "不通过"


def digest(row):
    body = {key: value for key, value in row.items() if key != "sha256"}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _token(value):
    return isinstance(value, str) and _TOKEN.fullmatch(value)


def _numbers(data, fields):
    return (isinstance(data, dict) and not data.keys() - fields
            and all(type(v) in (int, float) and 0 <= v <= 1e12 and math.isfinite(v) for v in data.values()))


def validate(row, sn, robot):
    """Allow only the bounded measurement projection. Never accept inventory or arbitrary text."""
    if (not isinstance(row, dict) or not _FIELDS <= row.keys()
            or row.keys() - _FIELDS - _METRICS - LINKS.keys()
            or row["sn"] != sn or row["robot_id"] != robot or row["source_kind"] != "ros2"
            or row["code"] not in ("SYS-014", "SYS-015") or not isinstance(row["status"], str) or row["status"] not in STATES
            or type(row["restored"]) is not bool or not isinstance(row["measurement_id"], str)
            or not re.fullmatch("[0-9a-f]{64}", row["measurement_id"])
            or row["report_id"] is not None and not _token(row["report_id"])
            or not isinstance(row["saved"], str) or len(row["saved"]) > 48
            or datetime.fromisoformat(row["saved"].replace("Z", "+00:00")).tzinfo is None):
        raise ValueError("无线档案的样品、机器人、来源或测量信息无效")
    image = row["image"]
    if (not isinstance(image, dict) or set(image) != {"uuid", "version", "build"}
            or not isinstance(image["uuid"], str) or not _token(image["version"])
            or str(UUID(image["uuid"])) != image["uuid"].lower()
            or not re.fullmatch(r"(?:[0-9]+\.[0-9]+\.[0-9]+-trunk-)?2\.0\.5", image["version"])
            or image["build"] not in (None, "") and not _token(image["build"])):
        raise ValueError("无线档案的镜像身份无效")
    if (not _numbers({k: row[k] for k in row.keys() & _METRICS}, _METRICS)
            or any(not _numbers(row[k], {"sent", "received", "avg_ms", "max_ms", "mbps"})
                   for k in row.keys() & LINKS.keys())
            or row["verdict"] != verdict(row) or row["sha256"] != digest(row)):
        raise ValueError("无线测量数据或摘要校验异常")
    return row["measurement_id"]


def merge(sn, robot, *groups):
    records = {}
    for group in groups:
        if not isinstance(group, list):
            raise ValueError("无线档案格式错误")
        for row in group:
            key = validate(row, sn, robot)
            if records.setdefault(key, row) != row:
                raise ValueError("同一无线测量编号对应不同内容，请核对原件")
    return records
