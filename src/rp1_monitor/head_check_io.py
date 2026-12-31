"""Native-only ADB checks on the selected Linux head. No motion or calibration commands."""
import logging
import re
import shlex
import subprocess
from uuid import UUID, uuid4

from . import head_versions
from .head_checks import SSID, assess_av, usable_ip, wifi_verdict
from .logging_setup import new_incident, registry, scrub

# A busy toolkit may own the display, camera or an active calibration. Never stop it.
_QUICK = """\
test -x /usr/bin/roboparty-head-toolkit || exit 127
if systemctl is-active --quiet roboparty-head-toolkit.service ||
   pgrep -f '^([^ ]*/)?(python3([.0-9]*)? +)?([^ ]*/)?roboparty-head-toolkit +(ui|run)( |$)' >/dev/null ||
   python3 -c 'import socket; socket.create_connection(("127.0.0.1",8776),1).close()' 2>/dev/null
then exit 75; fi
exec timeout -s INT 120 /usr/bin/roboparty-head-toolkit selfcheck quick 2>&1"""
_ID = "cat /proc/device-tree/model && echo && cat /proc/sys/kernel/random/boot_id && id -u"


def _incident(action, error=None):
    number = new_incident()
    logging.getLogger("rp1.factory").error(
        "head.%s %s", action, type(error).__name__ if error else "incomplete",
        extra={"incident": number}, exc_info=error or False)
    return number


class _Head:
    def __init__(self, boards):
        info = boards["head"]
        if info["error"]:
            raise ValueError("未读取头板身份")
        self.target = info["address"] + ":5555"
        raw = head_versions._adb("-s", self.target, "shell", _ID)
        model, boot, uid = raw.decode("ascii").replace("\0", "").splitlines()
        if model.strip() != info["model"] or not uid.isdecimal() or str(UUID(boot)) != boot:
            raise ValueError("头板型号或开机状态发生变化")
        self.boot, self.root = boot, uid == "0"

    def run(self, command, *, secret=None, admin=False, timeout=12):
        # Bind each operation and its reply to the same boot, even after an ADB reconnect.
        guard = f'test "$(cat /proc/sys/kernel/random/boot_id)" = "{self.boot}" || exit 91'
        prefix = "sudo -n " if admin and not self.root else ""
        remote = (f"{guard}; {prefix}sh -c " + shlex.quote("export LC_ALL=C.UTF-8\n" + command)
                  + f'; rc=$?; {guard}; exit "$rc"')
        args, env = head_versions.adb_command("-s", self.target, "shell", "-T", remote)
        result = subprocess.run(args, input=secret or b"", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=env, timeout=timeout, check=False)
        if result.returncode == 91 or len(result.stdout) > 65536:
            raise ValueError("头板会话已变化或回执异常")
        return result.returncode, result.stdout.decode("utf-8", "replace")

    def read(self, command):
        rc, text = self.run(command)
        if rc:
            raise ValueError("头板网卡读取中断")
        return text.strip()


def av_receipt(rc, output):
    """Only keep bounded/scrubbed item results, summary and warnings, never the live ADB log."""
    issue = {75: "busy", 124: "timeout", 126: "permission", 127: "missing"}.get(rc, "")
    lines = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("[quick] ") and re.match(r"(?:✅|❌|⏭|完成|警告)", line[8:]):
            clean = "".join(c if ord(c) >= 32 else " " for c in scrub(line))
            if len(clean) > 360 or len(lines) >= 16:
                issue = "truncated"
            if len(lines) < 16:
                lines.append(clean[:360])
    if not lines and not issue:
        issue = "transport"
    data = dict(exit_code=rc, lines=lines, issue=issue, incident="")
    if assess_av(data)[0] != "pass":
        data["incident"] = _incident("av." + (issue or "result"))
    return data


def quick(context, ip):
    boards = head_versions.read(context, ip)
    try:
        head = _Head(boards)
        rc, output = head.run(_QUICK, timeout=145)
        data = av_receipt(rc, output)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        data = dict(exit_code=None, lines=[], issue="timeout" if isinstance(exc, subprocess.TimeoutExpired)
                    else "transport", incident=_incident("av", exc))
    return boards, data


def _wireless_state(head, dev):
    # The actual AP and the IPv4 must come from the same wireless interface.
    def active_ap():
        raw = head.read(f"nmcli -t -f ACTIVE,SSID,SIGNAL device wifi list ifname {dev} --rescan no")
        matches = [line for line in raw.splitlines() if line.startswith("yes:")]
        return matches[0] if len(matches) == 1 and matches[0].startswith(f"yes:{SSID}:") else None

    ap = active_ap()
    if not ap:
        return False, "", None
    value = ap.rsplit(":", 1)[-1]
    signal = int(value) if value.isdecimal() and int(value) <= 100 else None
    raw = head.read(f"ip -o -4 addr show dev {dev} scope global")
    addresses = re.findall(r"\binet ([0-9.]+)/\d+", raw)
    address = next((x for x in addresses if usable_ip(x)), "")
    # Disconnect or roaming to a different SSID during DHCP must not count.
    if address and not active_ap():
        return False, "", None
    return True, address, signal


def _connect(head, dev, password):
    # Create only a memory profile, never put a PSK on the command line or in a saved profile.
    profile = "rp1-wifi-" + uuid4().hex
    command = f"""\
nmcli --wait 5 connection add type wifi ifname {dev} con-name {profile} autoconnect no save no \
ssid {SSID} wifi-sec.key-mgmt wpa-psk wifi-sec.psk-flags 2 ipv4.never-default yes \
ipv6.never-default yes </dev/null >/dev/null 2>&1 || exit 78
if ! nmcli --wait 45 connection up id {profile} ifname {dev} passwd-file /dev/stdin >/dev/null 2>&1; then
    nmcli --wait 5 connection delete id {profile} >/dev/null 2>&1
    exit 79
fi"""
    rc, _ = head.run(command, secret=("802-11-wireless-security.psk:" + password + "\n").encode(),
                     admin=True, timeout=65)
    if rc not in (0, 79):
        raise ValueError("无法创建头板临时连接，请核对 NetworkManager 权限")


def _measure(head, password, cancel):
    def receipt(reason, device="", ssid="", ip="", signal=None):
        data = dict(reason=reason, device=device, ssid=ssid, ipv4=ip, signal=signal, incident="")
        if wifi_verdict(data) != "pass":
            data["incident"] = _incident("wifi." + reason)
        return data

    raw = head.read("nmcli -t -f DEVICE,TYPE device status")
    radios = [s.split(":")[0] for s in raw.splitlines() if re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}:wifi", s)]
    dev = "wlan0" if "wlan0" in radios else radios[0] if len(radios) == 1 else ""
    if not dev or head.read("nmcli radio wifi") != "enabled":
        return receipt("radio")
    linked, address, signal = _wireless_state(head, dev)
    if (not linked or not address) and not cancel.is_set():
        _connect(head, dev, password)
        for _ in range(5):
            if cancel.is_set():
                break
            linked, address, signal = _wireless_state(head, dev)
            if (linked and address) or cancel.wait(1):
                break
    if not linked:
        return receipt("association", dev)
    return receipt("connected" if address else "no_ip", dev, SSID, address, signal)


def wifi(context, password, cancel):
    if not password or any(c in password for c in "\r\n\0"):
        raise ValueError("请填写本次工位 Wi-Fi 密码")
    with registry.using(password):
        boards = head_versions.read(context, head_versions.HEAD_IP)
        try:
            data = _measure(_Head(boards), password, cancel)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            data = dict(device="", ssid="", ipv4="", signal=None, reason="unavailable",
                        incident=_incident("wifi", exc))
    return boards, data
