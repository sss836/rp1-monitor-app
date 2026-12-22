"""Read-only Linux NetworkManager inventory. Shared by the PC and the fixed SSH helper."""
import hashlib
import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path

IFNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}")
MAC = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")


def ap_name(sn):
    if not isinstance(sn, str) or not sn.strip() or len(sn) > 96 or any(ord(c) < 32 for c in sn):
        raise ValueError("请核对样品 SN")
    sn = sn.strip()
    name = sn if sn.upper().startswith("RP1-") else "RP1-" + sn
    if re.fullmatch(r"(?i:RP1)-[A-Za-z0-9_.-]{1,28}", name):
        return name
    slug = re.sub("[^A-Za-z0-9_.-]+", "-", name[4:]).strip("-.")[:15]
    return "RP1-" + (slug + "-" if slug else "") + hashlib.sha256(sn.encode()).hexdigest()[:12]


def command(args, *, timeout=6, data=None, optional=False):
    # Never echo commands, child output or credential input in errors.
    env = {**os.environ, "LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}
    proc = subprocess.run(args, input=data if data is not None else "", timeout=timeout,
                          capture_output=True, text=True, errors="replace", env=env)
    if proc.returncode and not optional:
        raise ValueError(f"{Path(args[0]).name} 执行失败，退出码 {proc.returncode}")
    if args[0] == "ping" and proc.returncode == 1:
        # A completed probe with zero replies carries usable packet counts.
        return proc.stdout
    return proc.stdout if not proc.returncode else ""


def active_wifi(device):
    output = command(["nmcli", "-t", "-e", "no", "-f", "ACTIVE,BSSID,FREQ,SIGNAL,SSID",
                      "dev", "wifi", "list", "ifname", device, "--rescan", "no"], optional=True)
    for line in output.splitlines():
        match = re.fullmatch(r"yes:([0-9a-fA-F:]{17}):(\d+) MHz:(\d+):(.*)", line)
        if match and MAC.fullmatch(match[1]):
            return dict(bssid=match[1].lower(), freq_mhz=int(match[2]), signal_pct=int(match[3]), ssid=match[4])
    return {}


def device_info(device):
    if not IFNAME.fullmatch(device):
        raise ValueError("网卡名称无效")
    columns = "GENERAL.TYPE,GENERAL.STATE,GENERAL.DRIVER,GENERAL.HWADDR,GENERAL.CON-UUID,IP4.ADDRESS,IP4.GATEWAY,DHCP4.OPTION"
    lines = command(["nmcli", "-t", "-e", "no", "-f", columns, "dev", "show", device])
    fields = dict(line.split(":", 1) for line in lines.splitlines() if ":" in line)
    leases = {}
    for key, val in fields.items():
        if key.startswith("DHCP4.OPTION"):
            name, _, value = val.partition(" = ")
            if name in ("dhcp_server_identifier", "ip_address", "routers"):
                leases[name] = value
    row = dict(device=device, type=fields.get("GENERAL.TYPE"), driver=fields.get("GENERAL.DRIVER"),
               state=fields.get("GENERAL.STATE", ""), mac=fields.get("GENERAL.HWADDR", "").lower(),
               ipv4=fields.get("IP4.ADDRESS[1]", ""), gateway=fields.get("IP4.GATEWAY") or leases.get("routers", ""),
               dhcp=leases.get("dhcp_server_identifier", ""), lease_ip=leases.get("ip_address", ""))
    if row["type"] == "wifi" and row["state"].startswith("100 "):
        row.update(active_wifi(device))
    return row


def inventory():
    devices = []
    status = command(["nmcli", "-t", "-e", "no", "-f", "DEVICE,TYPE", "device", "status"])
    for line in status.splitlines():
        device, _, kind = line.partition(":")
        if not IFNAME.fullmatch(device) or kind not in ("ethernet", "wifi"):
            continue
        if kind == "ethernet" and not Path("/sys/class/net", device, "device").exists():
            continue
        devices.append(device_info(device))
    return devices


def route(ip, source=None):
    target = str(ipaddress.IPv4Address(ip))
    args = ["ip", "-j", "-4", "route", "get", target]
    if source:
        args.extend(["from", str(ipaddress.IPv4Address(source))])
    rows = json.loads(command(args))
    if not rows or not rows[0].get("dev"):
        raise ValueError("无法确认测试流量路径")
    return rows[0]


def dhcp_duration(device, ip, since):
    """Time between this association's transaction and matching lease, on one host clock."""
    if not IFNAME.fullmatch(device):
        raise ValueError("网卡名称无效")
    output = command(["journalctl", "-q", "-b", "-u", "NetworkManager", "--no-pager",
                      "-n", "500", "-o", "short-monotonic", "--since", "5 minutes ago"], optional=True)
    start = None
    for line in output.splitlines():
        stamp = re.match(r"\[\s*(\d+\.\d+)\]", line)
        event = line.partition(f"dhcp4 ({device}): ")[2]
        if not event or not stamp or float(stamp[1]) < since:
            continue
        if "beginning transaction" in event:
            start = float(stamp[1])
        elif "no lease" in event or "canceled" in event:
            start = None
        elif start is not None and "new lease" in event and "acd pending" not in event:
            if re.search(r"address=" + re.escape(ip) + r"(?:,|\s|$)", event):
                return round(1000 * (float(stamp[1]) - start), 2)
    return None


def image_key(env):
    from uuid import UUID

    if not isinstance(env, dict) or env.get("changed"):
        raise ValueError("镜像身份待确认，请重新执行 RP002")
    for name in ("image", "runtime"):
        fields = env.get(name)
        if (not isinstance(fields, dict) or fields.get("duplicate") or fields.get("BOARD") != "robopi2"
                or not re.fullmatch(r"(?:[0-9]+\.[0-9]+\.[0-9]+-trunk-)?2\.0\.5", str(fields.get("VERSION")))
                or fields.get("REVISION") != fields.get("VERSION")):
            raise ValueError("无线测试仅支持出厂、运行及修订均为 2.0.5 的 RoboPi2")
    if env["image"]["VERSION"] != env["runtime"]["VERSION"]:
        raise ValueError("镜像版本与运行版本不一致")
    uuid = env["image"].get("IMAGE_UUID")
    if not isinstance(uuid, str) or str(UUID(uuid)) != uuid.lower():
        raise ValueError("镜像 UUID 未核对")
    return {"uuid": uuid, "version": env["image"]["VERSION"],
            "build": env["image"].get("BUILD_REPOSITORY_COMMIT")}


def checked_ip(row):
    if not row.get("ipv4"):
        raise ValueError("未取得 IPv4 地址")
    addr = ipaddress.IPv4Interface(row["ipv4"])
    if not row.get("dhcp") or row.get("lease_ip") != str(addr.ip):
        raise ValueError("没有与当前地址一致的 DHCP 租约，不能使用静态地址代替")
    return addr
