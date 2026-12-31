"""Shared SYS-016 record checks for the desktop and the in-memory RK3588 ledger helper."""
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv4Network
from uuid import UUID

from .head_checks import assess_av, wifi_verdict
from .head_gamepad import is_quick
from .head_gamepad import validate as validate_gamepad
from .head_gamepad import verdict as gamepad_verdict

NX_IP = "192.168.137.4"
HEAD_IP = "192.168.137.3"
NAMES = {"main": "主控", "nx": "NX", "head": "交互头"}
# Primary package first. These are installed versions, never inferred from an image or a reference.
PACKAGES = {
    "main": ("robopi-addon", "roboparty-rp-server", "roboparty-bms"),
    "nx": ("roboparty-nvi", "nvidia-l4t-core"),
    "head": ("roboparty-headapp", "roboparty-rp-head"),
}
MODELS = {"nx": "Jetson Orin NX", "head": "Orange Pi Zero 3W"}
VERSION = re.compile(r"[0-9][a-zA-Z0-9.:+~-]{0,127}")
MAIN_IP = "192.168.137.250"
NX_HEAD_IP = "192.168.137.2"
# A wireless ADB address is only for reaching the head's shell. It is never a ping target.
ROUTES = {
    "main_nx": ("main", "nx", MAIN_IP, NX_IP),
    "nx_main": ("nx", "main", NX_IP, MAIN_IP),
    "main_head": ("main", "head", MAIN_IP, HEAD_IP),
    "head_main": ("head", "main", HEAD_IP, MAIN_IP),
    "nx_head": ("nx", "head", NX_HEAD_IP, HEAD_IP),
    "head_nx": ("head", "nx", HEAD_IP, NX_HEAD_IP),
}


def head_ip(value):
    try:
        address = IPv4Address(value.strip())
    except (AttributeError, ValueError):
        raise ValueError("请输入头板的 IPv4 地址，无需端口") from None
    if (not any(address in IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
            or str(address) in {NX_IP, "192.168.137.1", "192.168.137.2", "192.168.137.250"}):
        raise ValueError("请填本台交互头的内网 IP，不能使用主控、NX 或工位地址")
    return str(address)


def _matches(board, model):
    return (isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9 .,()/+_:-]{1,160}", model)
            and MODELS[board].lower().replace(" ", "") in model.lower().replace(" ", ""))


def validate_boards(boards):
    if not isinstance(boards, dict) or boards.keys() != PACKAGES.keys():
        raise ValueError("三板版本回执不完整")
    for board, row in boards.items():
        if not isinstance(row, dict) or row.keys() != {"model", "address", "versions", "error"}:
            raise ValueError("板卡版本字段不完整")
        versions, error = row["versions"], row["error"]
        if (not isinstance(versions, dict) or set(versions) - set(PACKAGES[board])
                or any(not isinstance(v, str) or not VERSION.fullmatch(v) for v in versions.values())
                or not isinstance(error, str) or len(error) > 200):
            raise ValueError("板卡版本数据无效")
        if board == "main":
            if row["address"] != "SSH" or row["model"] or error:
                raise ValueError("主控版本来源不符")
        elif ((board == "nx" and row["address"] != NX_IP)
              or (board == "head" and head_ip(row["address"]) != row["address"])
              or (error and (row["model"] or versions)) or (not error and not _matches(board, row["model"]))):
            raise ValueError("板卡来源、型号和版本数据不符")
    return boards


def unavailable(key, reason):
    _, _, source, target = ROUTES[key]
    return dict(source=source, target=target, sent=None, received=None, avg_ms=None, error=reason)


def validate_pings(rows, boards=None):
    if not isinstance(rows, dict) or rows.keys() != ROUTES.keys():
        raise ValueError("三板互通缺少方向或重复")
    for key, row in rows.items():
        template = unavailable(key, "")
        if (not isinstance(row, dict) or row.keys() != template.keys()
                or row["source"] != template["source"] or row["target"] != template["target"]
                or not isinstance(row["error"], str) or len(row["error"]) > 200):
            raise ValueError("互通方向或回执字段不符")
        if boards and boards[ROUTES[key][0]]["error"] and not row["error"]:
            raise ValueError("来源板卡未核实，不能采用该方向的测试结果")
        if row["error"]:
            if row != unavailable(key, row["error"]):
                raise ValueError("未完成的互通检查不得填写实测值")
            continue
        sent, received, avg = row["sent"], row["received"], row["avg_ms"]
        if (type(sent) is not int or sent != 4 or type(received) is not int or not 0 <= received <= 4
                or (avg is not None and (not received or type(avg) not in (float, int)
                                         or not 0 <= avg <= 1e9 or not math.isfinite(avg)))):
            raise ValueError("互通收发数量或平均延时无效")
    return rows


def validate_changes(changes, note):
    if (not isinstance(changes, dict) or not changes or set(changes) - {"network", "gamepad", "quick", "yaw", "pitch", "av_observation"}
            or ("av_observation" in changes and len(changes) != 1)
            or any(v not in ("pass", "fail") and (k, v) != ("quick", "av_only") for k, v in changes.items())):
        raise ValueError("请至少登记一个实际测试结果")
    if not isinstance(note, str) or len(note) > 500 or "\0" in note:
        raise ValueError("备注最多 500 个字，请检查输入")


def validate_payload(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("station"), str) or not raw["station"] or len(raw["station"]) > 128:
        raise ValueError("交互头记录缺少工位来源")
    if set(raw) in ({"boards", "station"}, {"boards", "station", "pings"}, {"boards", "station", "gamepad"},
                    {"boards", "station", "head_wifi"}, {"boards", "station", "av"}):
        validate_boards(raw["boards"])
        if "av" in raw or "head_wifi" in raw:
            board = raw["boards"]["head"]
            if "av" in raw:
                if assess_av(raw["av"])[0] == "pass" and board["error"]:
                    raise ValueError("未识别头板，不能采用音视频通过记录")
            else:
                if board["address"] != HEAD_IP or (wifi_verdict(raw["head_wifi"]) == "pass" and board["error"]):
                    raise ValueError("头板无线测试需要通过有线地址识别头板")
        if "pings" in raw:
            validate_pings(raw["pings"], raw["boards"])
        if "gamepad" in raw:
            validate_gamepad(raw["gamepad"], raw["boards"])
    elif set(raw) == {"capture_id", "changes", "note", "station"}:
        if not isinstance(raw["capture_id"], str):
            raise ValueError("三板版本记录编号无效")
        validate_changes(raw["changes"], raw["note"])
    else:
        raise ValueError("交互头记录类型无效")
    return raw


def check_observation(changes, capture):
    if "av_observation" in changes:
        if not capture.get("av") or assess_av(capture["av"])[0] != "pass":
            raise ValueError("请先完成四项音视频自动快检，不能人工放行程序异常")


def _digest(data):
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(body) > 24 * 1024:
        raise ValueError("单条交互头记录超出大小限制")
    return hashlib.sha256(body).hexdigest()


def pack(record):
    """Keep the original ID, station, observation time and measured values on every copy."""
    row = dict(record)
    payload = row["payload"] = validate_payload(json.loads(row["payload"]))
    if pad := payload.get("gamepad"):
        row["gamepad_result"] = dict(mode="quick" if is_quick(pad) else "full", verdict=gamepad_verdict(pad))
    return dict(row, sha256=_digest(row))


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("交互头记录时间无效")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("交互头记录时间缺少时区")
    return stamp.astimezone(timezone.utc)


def merge(sn, robot, *groups):
    """Union immutable SYS-016 captures, checking references before publishing anything."""
    records = {}
    fields = {"id", "sn", "cycle_id", "robot_id", "observed_at", "payload", "sha256"}
    for group in groups:
        if not isinstance(group, list):
            raise ValueError("交互头档案格式无效")
        for row in group:
            if (not isinstance(row, dict) or not fields <= row.keys() or row.keys() - fields - {"gamepad_result"}
                    or row["sn"] != sn or row["robot_id"] != robot
                    or not isinstance(row["id"], str) or str(UUID(row["id"])) != row["id"]
                    or not isinstance(row["cycle_id"], str)
                    or not re.fullmatch(re.escape(sn) + r"#[1-9][0-9]{0,3}", row["cycle_id"])
                    or row["sha256"] != _digest({k: v for k, v in row.items() if k != "sha256"})):
                raise ValueError("交互头档案的样品、机器人、轮次或校验值无效")
            _timestamp(row["observed_at"])
            payload = validate_payload(row["payload"])
            pad = payload.get("gamepad")
            if pad:
                if row.get("gamepad_result") != dict(mode="quick" if is_quick(pad) else "full",
                                                      verdict=gamepad_verdict(pad)):
                    raise ValueError("手柄测试模式或结论与实测证据不符")
            elif "gamepad_result" in row:
                raise ValueError("手柄测试缺少原始记录")
            if records.setdefault(row["id"], row) != row:
                raise ValueError("同一交互头记录编号对应不同内容，请核对两端原件")
    for row in records.values():
        if "changes" in row["payload"]:
            capture = records.get(row["payload"]["capture_id"])
            if (not capture or "boards" not in capture["payload"] or row["cycle_id"] != capture["cycle_id"]
                    or _timestamp(row["observed_at"]) < _timestamp(capture["observed_at"])):
                raise ValueError("头部快检缺少同轮次的原始三板版本")
            check_observation(row["payload"]["changes"], capture["payload"])
    return records
