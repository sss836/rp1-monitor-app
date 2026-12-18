"""Short-lived, fixed robot Wi-Fi checks, sent only by the native desktop."""

import fcntl
import ipaddress
import json
import os
import re
import select
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .image_environment import identity
    from .wifi_device import (
        MAC,
        ap_name,
        checked_ip,
        command,
        device_info,
        dhcp_duration,
        image_key,
        inventory,
    )

AP_CONFIG = Path("/etc/default/robopi-wifi-ap")
SERVICE = "robopi-wifi-ap.service"
STA, AP = "wlan0", "wlan1"


def emit(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def nm_field(name, device):
    return command(["nmcli", "-g", "GENERAL." + name, "device", "show", device]).strip()


def check_target(request):
    if image_key(identity()) != request["image"]:
        raise ValueError("镜像已变化，请重新核对 RP002")
    if request["action"] not in ("inventory", "scan", "sta", "ap"):
        raise ValueError("未知测试")
    if request["action"] in ("sta", "ap") and command(
        ["systemctl", "show", "-p", "ActiveState", "--value", SERVICE]).strip() not in ("inactive", "failed"):
        raise ValueError("机器人原热点正在使用，请先在现场核对，未接管已有服务")


def ap_settings():
    # Read only selected non-secret keys. The original root-owned file stays in place.
    values = {}
    for line in AP_CONFIG.read_text().splitlines():
        key, sep, v = line.partition("=")
        if sep and key in {"WIFI_AP_IFACE", "WIFI_AP_UPLINK", "WIFI_AP_CHANNEL",
                           "WIFI_AP_ADDR", "WIFI_AP_HW_MODE", "WIFI_AP_COUNTRY"}:
            values[key[8:].lower()] = v.strip().strip("\"'")
    return values


def scan_networks():
    # SSID goes last so that colons in a network name are left untouched.
    output = command(["nmcli", "-t", "-e", "no", "-f", "FREQ,SIGNAL,SECURITY,SSID",
                      "dev", "wifi", "list", "ifname", STA, "--rescan", "yes"], timeout=16)
    by_name = {}
    for line in output.splitlines():
        match = re.fullmatch(r"(\d+) MHz:(\d+):([^:]*):(.+)", line)
        if not match or not match[4].isprintable() or not 0 < len(match[4].encode()) <= 32:
            continue
        freq, signal, security, name = match.groups()
        row = dict(ssid=name, signal=int(signal), freq=int(freq), security=security,
                   supported="WPA2" in security and "802.1X" not in security)
        prev = by_name.get(name)
        if not prev or (row["supported"], row["signal"]) > (prev["supported"], prev["signal"]):
            by_name[name] = row
    return sorted(by_name.values(), key=lambda r: (-r["signal"], r["ssid"]))[:256]


def profile_uuid(device):
    value = nm_field("CON-UUID", device)
    return str(uuid.UUID(value)) if value else ""


def test_sta(req):
    ssid, secret = req["ssid"], req["secret"]
    if (not 1 <= len(ssid.encode()) <= 32 or not 8 <= len(secret.encode()) <= 63
            or any(ord(c) < 32 for c in ssid + secret)):
        raise ValueError("请检查工位 SSID 和 WPA2 密码长度")
    old = profile_uuid(STA)
    if nm_field("NM-MANAGED", STA) != "yes" or (not old and not nm_field("STATE", STA).startswith("30 ")):
        raise ValueError("wlan0 未由 NetworkManager 管理，未切换网络")
    old_addr = device_info(STA)["ipv4"]
    uid = str(uuid.uuid4())
    added = False
    try:
        command(["nmcli", "con", "add", "save", "no", "type", "wifi", "ifname", STA,
                 "con-name", "RP1-test-" + uid, "connection.uuid", uid, "ssid", ssid,
                 "connection.autoconnect", "no", "ipv4.method", "auto", "ipv4.never-default", "yes",
                 "ipv4.ignore-auto-dns", "yes", "ipv6.method", "disabled",
                 "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk-flags", "2"])
        added = True
        begin = time.monotonic()
        command(["nmcli", "--wait", "25", "con", "up", "uuid", uid, "ifname", STA,
                 "passwd-file", "/dev/stdin"], data="802-11-wireless-security.psk:" + secret + "\n", timeout=29)
        elapsed = round((time.monotonic() - begin) * 1000, 2)
        sta = device_info(STA)
        addr = checked_ip(sta)
        if profile_uuid(STA) != uid or sta.get("ssid") != ssid or not sta.get("bssid"):
            raise ValueError("实际接入的工位 Wi-Fi 与预期不一致")
        dhcp = dhcp_duration(STA, str(addr.ip), begin)
        ping = ""
        if sta["gateway"] and ipaddress.IPv4Address(sta["gateway"]) in addr.network:
            ping = command(["ping", "-n", "-q", "-I", STA, "-c", "5", "-W", "2", "-i", "0.2",
                            sta["gateway"]], timeout=6, optional=True)
        emit(sta=sta, connect_ms=elapsed, dhcp_ms=dhcp, gateway_ping=ping)
    finally:
        if added:
            command(["nmcli", "--wait", "8", "con", "delete", "uuid", uid], timeout=11, optional=True)
            if old and profile_uuid(STA) != old:
                command(["nmcli", "--wait", "20", "con", "up", "uuid", old, "ifname", STA], timeout=24)
            deadline = time.monotonic() + 6
            while True:
                profiles = command(["nmcli", "-t", "-f", "UUID", "con", "show"]).splitlines()
                current = device_info(STA)
                restored = (profile_uuid(STA) == old and uid not in profiles
                            and current["state"].startswith("100 " if old else "30 ")
                            and (bool(current["ipv4"]) == bool(old_addr)))
                if restored or time.monotonic() >= deadline:
                    emit(restored=restored)
                    break
                time.sleep(.25)


def iw_info():
    return command(["iw", "dev", AP, "info"])


def ap_details(expected, info, addr):
    def field(name):
        match = re.search(r"^\s*" + name + r"[ \t]+(.+)$", info, re.M)
        return match[1].strip() if match else ""
    mac = field("addr").lower()
    channel = re.match(r"(\d+) \((\d+) MHz\)", field("channel"))
    if field("type") != "AP" or field("ssid") != expected or not MAC.fullmatch(mac) or not channel:
        raise ValueError("没有读取到预期热点名、BSSID 或信道")
    return dict(ssid=expected, bssid=mac, channel=int(channel[1]), freq_mhz=int(channel[2]), addr=addr)


def region():
    match = re.search(r"^country ([A-Z0-9]{2}):", command(["iw", "reg", "get"]), re.M)
    if not match:
        raise ValueError("无法读取原始无线区域")
    return match[1]


# The SSH helper renews the lease only while the desktop is responsive.
# EOF (helper exit) or silence (helper wedged) also runs the stop trap.
AP_SCRIPT = """
set -eu
service=/opt/roboparty/bin/robopi-wifi-ap
trap 'timeout -k 2 12 "$service" stop >/dev/null || exit 1' EXIT
timeout -k 2 15 "$service" start >/dev/null
echo READY
while IFS= read -r -t 75 message; do
    [ "$message" = "alive" ] || break
done
"""


@contextmanager
def hotspot(sn):
    opts = ap_settings()
    name = ap_name(sn)
    addr = ipaddress.IPv4Interface(opts["addr"])
    if (opts.get("iface") != AP or opts.get("uplink") != STA or addr.network.prefixlen != 24
            or not addr.ip.is_private or addr.ip.is_loopback or addr.ip.is_link_local
            or int(str(addr.ip).split(".")[-1]) != 1):
        raise ValueError("当前配置不符合 wlan1 独立热点与 /24 网段要求")
    before = iw_info()
    original = region()
    uplink = profile_uuid(STA)
    managed = nm_field("NM-MANAGED", AP)
    flags = int(Path("/sys/class/net/wlan1/flags").read_text().strip(), 16)
    if ("type managed" not in before or flags & 1 or profile_uuid(AP)
            or json.loads(command(["ip", "-j", "address", "show", "dev", AP]))[0]["addr_info"]):
        raise ValueError("wlan1 已在使用，未修改现有连接")
    if any(p.read_text().strip() == "wlan" and
           any((p.parent / k).read_text().strip() == "1" for k in ("soft", "hard"))
           for p in Path("/sys/class/rfkill").glob("rfkill*/type")):
        raise ValueError("Wi-Fi 已被禁用，请现场核对")
    with tempfile.TemporaryDirectory(prefix="rp1-wifi-", dir="/run") as tmp:
        config = Path(tmp) / "ap.conf"
        # Only a validated ASCII identifier is appended to the shell defaults.
        config.write_bytes(AP_CONFIG.read_bytes() + f"\nWIFI_AP_SSID={name}\nWIFI_AP_NAT=no\n".encode())
        config.chmod(0o600)
        runtime = Path(tmp) / "state"
        runtime.mkdir(mode=0o700)
        started = time.monotonic()
        proc = subprocess.Popen(
            ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
             "-p", f"BindReadOnlyPaths={config}:{AP_CONFIG}", "-p", f"BindPaths={runtime}:/run/robopi-wifi-ap",
             "/bin/bash", "-c", AP_SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0)
        try:
            if not select.select([proc.stdout], [], [], 18)[0] or proc.stdout.readline().strip() != b"READY":
                raise ValueError("热点启动失败，请复查信道、驱动和 hostapd")
            ap = ap_details(name, iw_info(), str(addr))
            addresses = json.loads(command(["ip", "-j", "-4", "addr", "show", "dev", AP]))[0]["addr_info"]
            if not any(f"{a['local']}/{a['prefixlen']}" == str(addr) for a in addresses):
                raise ValueError("热点地址与设定不符")
            emit(ap=ap, start_ms=round((time.monotonic() - started) * 1000, 2), channel_setting=opts.get("channel"))
            yield ap, proc.stdin
        finally:
            proc.stdin.close()
            exit_code = proc.wait(timeout=18)
            proc.stdout.close()
            command(["ip", "link", "set", AP, "down"])
            if "type managed" not in iw_info():
                command(["iw", "dev", AP, "set", "type", "managed"])
            if region() != original:
                command(["iw", "reg", "set", original])
            if nm_field("NM-MANAGED", AP) != managed:
                command(["nmcli", "dev", "set", AP, "managed", managed])
            if uplink and not profile_uuid(STA):
                command(["nmcli", "--wait", "20", "con", "up", "uuid", uplink, "ifname", STA], timeout=24)
            addresses = json.loads(command(["ip", "-j", "addr", "show", "dev", AP]))[0]["addr_info"]
            emit(restored=exit_code == 0 and "type managed" in iw_info() and not addresses and profile_uuid(STA) == uplink
                 and region() == original and nm_field("NM-MANAGED", AP) == managed
                 and not int(Path("/sys/class/net/wlan1/flags").read_text().strip(), 16) & 1)


def ping_client(ap, peer, address, mode):
    dev = ipaddress.IPv4Interface(ap["addr"])
    ip = ipaddress.IPv4Address(address)
    if (not MAC.fullmatch(peer) or mode not in ("idle", "load") or ip not in dev.network
            or not 10 <= int(ip) - int(dev.network.network_address) <= 100):
        raise ValueError("热点客户端地址无效")
    link = command(["iw", "dev", AP, "station", "get", peer])
    if not re.search(r"^Station " + re.escape(peer) + r"\s", link, re.I | re.M):
        raise ValueError("客户端已断开")
    args = ["ping", "-n", "-I", AP, "-i", "0.2", "-c", "25" if mode == "load" else "100",
            "-W", "3", "-q", str(ip)]
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={**os.environ, "LC_ALL": "C"}, text=True) as proc:
        emit(pinging=True)
        deadline = time.monotonic() + (10 if mode == "load" else 26)
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                proc.terminate()
                raise ValueError("Ping 超时")
            if select.select([sys.stdin], [], [], .1)[0]:
                proc.terminate()
                return
        output = proc.stdout.read(1024)
        emit(ping=output)


def wait_client(ap, lease):
    server = None
    try:
        while True:
            # This is a per-message timeout, never a limit on operator wait time.
            if not select.select([sys.stdin], [], [], 60)[0]:
                raise ValueError("上位机通信中断，正在关闭测试热点")
            line = sys.stdin.readline(256)
            if not line or line.strip() == "finish":
                return
            lease.write(b"alive\n")
            lease.flush()
            if line.strip() == "keepalive":
                emit(alive=True)
                continue
            if line.startswith("verify "):
                peer = line[7:].strip()
                if not MAC.fullmatch(peer) or ap_details(ap["ssid"], iw_info(), ap["addr"]) != ap:
                    raise ValueError("无线身份发生变化")
                # Query only the selected PC's association on the active AP.
                link = command(["iw", "dev", AP, "station", "get", peer], optional=True)
                emit(associated=bool(re.search(r"^Station " + re.escape(peer) + r"\s", link, re.I | re.M)))
            elif line.startswith("ping ") and len(line.split()) == 4:
                ping_client(ap, *line.split()[1:])
            elif line.strip() == "server":
                if server:
                    server.wait(timeout=5)
                ip = ap["addr"].split("/")[0]
                with socket.socket() as sock:
                    sock.bind((ip, 0))
                    port = sock.getsockname()[1]
                server = subprocess.Popen(["/usr/bin/iperf3", "-s", "-1", "-B", ip, "-p", str(port),
                                           "--idle-timeout", "15"], stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                          user="nobody", group="nogroup", extra_groups=[])
                time.sleep(.25)
                if server.poll() is not None:
                    raise ValueError("主控 iperf3 监听失败")
                emit(port=port)
            else:
                raise ValueError("未知无线测试阶段")
    finally:
        if server and server.poll() is None:
            server.terminate()
            server.wait(timeout=4)


def run_robot():
    print("RP1_WIFI_READY", flush=True)
    request = json.loads(sys.stdin.readline(4096))
    check_target(request)
    reply = dict(devices=inventory(), settings=ap_settings())
    if request["action"] == "scan":
        reply["networks"] = scan_networks()
    emit(**reply)
    if request["action"] in ("inventory", "scan"):
        return
    with open("/run/rp1-monitor-wifi.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_target(request)
        if request["action"] == "sta":
            test_sta(request)
        else:
            with hotspot(request["sn"]) as (ap, lease):
                wait_client(ap, lease)


if __name__ == "__main__":
    try:
        run_robot()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        detail = str(exc)[:150] if type(exc) is ValueError else type(exc).__name__
        emit(error=detail)
        sys.exit(1)
    emit(done=True)
