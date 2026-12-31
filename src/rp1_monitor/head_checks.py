"""Pure checks shared by the native workstation and its in-memory RK archive helper."""
import re
from ipaddress import IPv4Address, IPv4Network

SSID = "RoboParty_5G"
WIFI_REASONS = {
    "connected": "已连接并获取无线 IPv4",
    "association": "未连上指定 Wi-Fi，请核对网络及密码",
    "no_ip": "已连接，未取得有效无线 IPv4",
    "radio": "未发现唯一的无线网卡或无线开关已关闭",
    "unavailable": "头板读取中断，请核对有线 ADB、权限及 NetworkManager",
}
AV_NAMES = ("屏幕", "摄像头", "扬声器", "麦克风")
AV_ISSUES = {
    "": "", "busy": "头板工具箱正在使用设备，请在头板首页退出后重试",
    "missing": "未找到头板快检程序", "timeout": "快检超时，请核对头板服务",
    "transport": "快检中断，请核对有线连接、ADB 授权和头板状态",
    "permission": "缺少头板执行权限，请核对 ADB 账户",
    "truncated": "快检输出过长，证据不完整",
}
ICONS = {"✅": "pass", "❌": "fail", "⏭": "incomplete"}
_ITEM = re.compile(r"^\[quick\]\s+(✅|❌|⏭)\ufe0f?\s+([^:：]+)[:：]\s*(.*)$")
_TOTAL = re.compile(r"^\[quick\]\s+完成[:：]\s*(\d{1,2}) 项 / (\d{1,2}) 通过 / (\d{1,2}) 失败 / (\d{1,2}) 跳过\s*$")


def usable_ip(value):
    try:
        ip = IPv4Address(value)
    except ValueError:
        return False
    return (str(ip) == value and not (ip.is_link_local or ip.is_loopback or ip.is_multicast or
            ip.is_unspecified or ip.is_reserved or ip in IPv4Network("192.168.137.0/24")
            or ip in IPv4Network("0.0.0.0/8")))


def _incident(value):
    return isinstance(value, str) and (not value or re.fullmatch("[0-9a-f]{8}", value))


def wifi_verdict(data):
    if (not isinstance(data, dict) or data.keys() != {"device", "ssid", "ipv4", "signal", "reason", "incident"}
            or not isinstance(data["device"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{0,15}", data["device"])
            or data["ssid"] not in ("", SSID) or not isinstance(data["ipv4"], str)
            or not isinstance(data["reason"], str) or data["reason"] not in WIFI_REASONS
            or not _incident(data["incident"])
            or (data["signal"] is not None and (type(data["signal"]) is not int or not 0 <= data["signal"] <= 100))):
        raise ValueError("交互头无线回执字段无效")
    reason = data["reason"]
    if ((reason in ("connected", "no_ip")) != bool(data["ssid"])
            or (reason in ("connected", "no_ip", "association") and not data["device"])
            or (not data["ssid"] and data["signal"] is not None)
            or (not usable_ip(data["ipv4"]) if reason == "connected" else bool(data["ipv4"]))):
        raise ValueError("交互头无线结论和网卡、SSID 或地址不一致")
    if reason == "connected":
        return "pass"
    return "fail" if reason in ("association", "no_ip") else "incomplete"


def wifi_text(data):
    values = [data["device"], data["ssid"] or "目标 " + SSID, data["ipv4"]]
    if data["signal"] is not None:
        values.append(f"信号 {data['signal']}%")
    values.append(WIFI_REASONS[data["reason"]])
    if data["incident"]:
        values.append("诊断编号 " + data["incident"])
    return " · ".join(filter(None, values))


def assess_av(data):
    """Recompute from the four individual status lines AND totals, never just exit 0."""
    if (not isinstance(data, dict) or data.keys() != {"exit_code", "lines", "issue", "incident"}
            or (data["exit_code"] is not None and (type(data["exit_code"]) is not int
                                                   or not -255 <= data["exit_code"] <= 255))
            or not isinstance(data["lines"], list) or len(data["lines"]) > 16
            or any(not isinstance(v, str) or len(v) > 360 or not v.startswith("[quick] ")
                   or any(ord(c) < 32 for c in v) for v in data["lines"])
            or not isinstance(data["issue"], str) or data["issue"] not in AV_ISSUES
            or not _incident(data["incident"])):
        raise ValueError("交互头音视频回执无效")
    rows, totals, invalid = {}, [], False
    for line in data["lines"]:
        if match := _ITEM.fullmatch(line):
            icon, name, message = match.groups()
            if name in rows or name not in AV_NAMES:
                invalid = True
            elif icon == "✅" and (not message.strip() or "未回放" in message):
                rows[name] = ("incomplete", message or "缺少结果说明")
            else:
                rows[name] = (ICONS[icon], message)
        elif match := _TOTAL.fullmatch(line):
            totals.append(tuple(int(x) for x in match.groups()))
        else:
            invalid = True
    passed = sum(v[0] == "pass" for v in rows.values())
    rc, issue = data["exit_code"], data["issue"]
    if any(v[0] == "fail" for v in rows.values()) or (rc == 1 and not issue):
        result = "fail"
    elif not issue and not invalid and rc == 0 and passed == 4 and totals == [(4, 4, 0, 0)]:
        result = "pass"
    else:
        result = "incomplete"
    detail = AV_ISSUES[issue] or ("缺项、跳过、警告或汇总不符" if result == "incomplete" else "")
    if not issue and any("未回放" in message for _, message in rows.values()):
        detail = "麦克风录音未回放，请核对头板播放器"
    note = f"程序通过 {passed}/4 · 退出码 {rc if rc is not None else '未知'}"
    if detail:
        note += " · " + detail
    if data["incident"]:
        note += " · 诊断编号 " + data["incident"]
    return result, rows, note
