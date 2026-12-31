"""Six fixed wired routes for SYS-016. Only the source board executes ping."""
import logging
import math
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import head_versions as reader
from .logging_setup import new_incident

MAIN_IP = "192.168.137.250"
NX_HEAD_IP = "192.168.137.2"
# A wireless ADB address is only for reaching the head's shell. It is never a ping target.
ROUTES = {
    "main_nx": ("main", "nx", MAIN_IP, reader.NX_IP),
    "nx_main": ("nx", "main", reader.NX_IP, MAIN_IP),
    "main_head": ("main", "head", MAIN_IP, reader.HEAD_IP),
    "head_main": ("head", "main", reader.HEAD_IP, MAIN_IP),
    "nx_head": ("nx", "head", NX_HEAD_IP, reader.HEAD_IP),
    "head_nx": ("head", "nx", reader.HEAD_IP, NX_HEAD_IP),
}
LABELS = {"pass": "通过", "fail": "不通过", "incomplete": "未完成"}


def direction(key):
    a, b, *_ = ROUTES[key]
    return f"{reader.NAMES[a]} → {reader.NAMES[b]}"


def unavailable(key, reason):
    _, _, source, target = ROUTES[key]
    return dict(source=source, target=target, sent=None, received=None, avg_ms=None, error=reason)


def parse(key, raw):
    text = raw.decode("utf-8", "replace")
    counts = re.findall(r"(?m)^\s*(\d+) packets transmitted,\s*(\d+) (?:packets )?received\b", text)
    if len(counts) != 1:
        raise ValueError("没有唯一的 ping 收发统计")
    sent, received = map(int, counts[0])
    if not (sent == 4 and 0 <= received <= sent):
        raise ValueError("未完成 4 次发送或收包数异常")
    rtt = re.search(r"(?:rtt|round-trip) min/avg/max(?:/[\w]+)?\s*=\s*[\d.]+/([\d.]+)/", text)
    avg = float(rtt[1]) if received and rtt else None
    return {**unavailable(key, ""), "sent": sent, "received": received, "avg_ms": avg}


def validate(rows, boards=None):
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


def status(row):
    if row["error"]:
        return "incomplete"
    return "pass" if row["received"] == 4 else "fail"


def passed(rows):
    return sum(status(row) == "pass" for row in rows.values())


def verdict(rows):
    states = {status(row) for row in validate(rows).values()}
    return "fail" if "fail" in states else "incomplete" if "incomplete" in states else "pass"


def readings(row):
    if not row or row["error"]:
        return "—", "—", "—"
    return (f"{row['received']}/{row['sent']}", f"{25 * (4 - row['received'])}%",
            f"{row['avg_ms']:g}" if row["avg_ms"] is not None else "—")


def describe(row):
    if row["error"]:
        return row["error"]
    packets, loss, avg = readings(row)
    return f"收/发 {packets}，丢包 {loss}，平均 {avg} ms"


def _measure(key, execute):
    _, _, source, target = ROUTES[key]
    # Return loss statistics even if ping exits 1 for zero replies. A transport
    # failure or missing summary is explicitly different from a measured 0/4.
    command = f"LC_ALL=C ping -n -I {source} -c 4 -W 2 {target} 2>&1 || :"
    try:
        return parse(key, execute(command))
    except (OSError, EOFError, ValueError, subprocess.TimeoutExpired) as exc:
        incident = new_incident()
        logging.getLogger("rp1.factory").exception("head.ping." + key, extra={"incident": incident})
        reason = "读取超时" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else "无有效统计，请检查源网口和连接"
        return unavailable(key, f"{reason}（诊断编号 {incident}）")


def ping_main(tunnel, robot):
    reader.check_ssh(tunnel, robot)
    return {key: _measure(key, lambda cmd: reader._ssh_output(tunnel, cmd))
            for key, route in ROUTES.items() if route[0] == "main"}


def _main(context):
    if context.get("tunnel"):
        return ping_main(context["tunnel"], context["robot_id"])
    return reader.station_read(context, pings=True)


def _adb_source(board, info):
    def execute(command):
        # Recheck the verified model in the same shell before starting each test.
        match = "test \"$(tr -d '\\000' < /proc/device-tree/model)\" = " + shlex.quote(info["model"])
        return reader._adb("-s", info["address"] + ":5555", "shell", match + " || exit 2; " + command)

    return {key: (unavailable(key, info["error"]) if info["error"] else _measure(key, execute))
            for key, route in ROUTES.items() if route[0] == board}


def run(context, address):
    boards = reader.read(context, address)
    with ThreadPoolExecutor(max_workers=3) as pool:
        main = pool.submit(_main, context)
        others = [pool.submit(_adb_source, b, boards[b]) for b in ("nx", "head")]
        rows = main.result()
        if not isinstance(rows, dict) or set(rows) != {"main_nx", "main_head"}:
            raise ValueError("主控互通方向不完整")
        for future in others:
            rows.update(future.result())
    return boards, validate(rows, boards)
