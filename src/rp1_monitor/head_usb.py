"""Read the interactive-head expansion hubs on NX, keeping the main TUI reports intact."""

import logging
import re
import subprocess
from datetime import datetime, timezone

from . import head_versions
from .logging_setup import new_incident

CHECKS = {"RP011", "RP012"}
HUB_2 = ("05e3", "0610")
HUB_3 = ("05e3", "0620")
# Device paths exclude usbN root hubs and x-y:z.n interface entries.
COMMAND = r"""set -e
test -d /sys/bus/usb/devices
cat /proc/device-tree/model
echo
for d in /sys/bus/usb/devices/[0-9]*-*; do
    case "$d" in *:*) continue ;; esac
    [ -d "$d" ] || continue
    v=$(cat "$d/idVendor")
    p=$(cat "$d/idProduct")
    c=$(cat "$d/bDeviceClass")
    s=$(cat "$d/speed")
    printf '%s\t%s\t%s\t%s\t%s\n' "$(basename "$d")" "$v" "$p" "$c" "$s"
done
echo END"""
DEVICE = re.compile(r"([0-9]+-[0-9]+(?:\.[0-9]+)*)\t([0-9a-f]{4})\t([0-9a-f]{4})\t([0-9a-f]{2})\t([0-9]{1,6}(?:\.[0-9]+)?)")


def parse(raw):
    if not isinstance(raw, str) or len(raw) > head_versions.MAX_BYTES:
        raise ValueError("NX USB 回执无效")
    lines = raw.splitlines()
    if len(lines) < 2 or lines[-1] != "END" or not head_versions._matches("nx", lines[0]):
        raise ValueError("NX 型号或 USB 清单结束标记不符")
    devices = {}
    for line in lines[1:-1]:
        match = DEVICE.fullmatch(line.lower())
        if not match or match[1] in devices:
            raise ValueError("NX USB 设备条目缺失或重复")
        devices[match[1]] = dict(device=match[1], vendor_id=match[2], product_id=match[3],
                                 device_class=match[4], speed_mbps=match[5])
    return list(devices.values())


def for_completed(target, status):
    """Called only in a native worker polling the explicitly requested test."""
    if not isinstance(status, dict) or not isinstance(status.get("job"), dict):
        return None
    job = status.get("job") or {}
    if (target["check"] not in CHECKS or not target["job_id"] or not status.get("enabled")
            or job.get("job_id") != target["job_id"] or not job.get("report_id")
            or job.get("state") != "completed" or job.get("plugin_id", target["check"]) != target["check"]
            or status.get("robot_id") != target["robot_id"] or status.get("source_kind") != "ros2"):
        return None
    try:
        device = head_versions._connect_adb(head_versions.NX_IP)
        output = head_versions._adb("-s", device, "shell", COMMAND)
        first, _, rows = output.partition(b"\n")
        raw = (first.rstrip(b"\0\r ") + b"\n" + rows).decode("ascii")
        parse(raw)
        error = ""
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        incident = new_incident()
        logging.getLogger("rp1.factory").exception("head.nx_usb", extra={"incident": incident})
        reason = str(exc) if type(exc) is ValueError else "请检查 NX 网线、ADB 授权及工位工具"
        raw, error = "", f"NX USB 未读到，{reason}（诊断编号 {incident}）"
    return dict(target, address=head_versions.NX_IP, report_id=job["report_id"], raw=raw, error=error,
                observed_at=datetime.now(timezone.utc).isoformat())


def inventory(proof, check, report, *, sn=None, batch_id=None):
    if not proof:
        raise ValueError("没有本次 NX USB 清单，请连接 NX 后重新检查")
    if (not isinstance(proof, dict) or check not in CHECKS or report.get("source_kind") != "ros2"
            or proof.get("address") != head_versions.NX_IP or proof.get("check") != check
            or proof.get("robot_id") != report.get("robot_id") or proof.get("report_id") != report.get("report_id")
            or not proof.get("job_id") or not proof.get("batch_id") or not proof.get("sn")
            or (sn is not None and proof["sn"] != sn) or (batch_id is not None and proof["batch_id"] != batch_id)):
        raise ValueError("NX USB 记录与本次检查不一致")
    if proof.get("error"):
        raise ValueError(proof["error"])
    if datetime.fromisoformat(proof["observed_at"]).tzinfo is None:
        raise ValueError("NX USB 记录时间缺少时区")
    return parse(proof["raw"])


def for_batch(sn, batch_id, reports, observations, previous):
    """Keep each observation with its original batch, including autosave retries."""
    if not batch_id:
        return {}
    saved = previous.get("nx_usb", {}) if previous.get("batch_id") == batch_id else {}
    result = {}
    for key in CHECKS.intersection(reports):
        report = reports[key]
        for proof in (saved.get(key), (observations or {}).get(key)):
            if (isinstance(proof, dict) and proof.get("sn") == sn and proof.get("batch_id") == batch_id
                    and proof.get("check") == key and proof.get("report_id") == report["report_id"]
                    and proof.get("robot_id") == report["robot_id"] and report["source_kind"] == "ros2"):
                result[key] = proof
                break
    return result
