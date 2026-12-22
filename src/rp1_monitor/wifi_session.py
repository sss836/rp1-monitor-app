"""Native-only, wired SSH control channel and interface-bound wireless measurements."""
import ipaddress
import json
import logging
import math
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import image_environment, wifi_device, wifi_runner
from .factory_board_profile import detected_image, environment_of, matching_release
from .factory_client import FactoryClient
from .logging_setup import new_incident
from .ssh_transport import SshTunnel
from .wifi_device import MAC, ap_name, checked_ip, dhcp_duration, image_key, inventory, route


def read_image_ssh(tunnel, robot, stream):
    """Read only the two release files over the already authenticated, wired connection."""
    peer = tunnel.transport.getpeername()[0]
    wired(peer, [wifi_device.device_info(route(peer)["dev"])])
    state = FactoryClient(tunnel.url, timeout=5).probe()
    if (state.get("robot_id"), state.get("source_kind"), state.get("stream_id")) != (robot, "ros2", stream):
        raise ValueError("采集身份或数据流已变化，请重新核验镜像")
    code = Path(image_environment.__file__).read_text() + "\nimport json\nprint(json.dumps(identity()))"
    channel = tunnel.transport.open_session(timeout=5)
    try:
        channel.settimeout(7)
        channel.exec_command(shlex.join(["/usr/bin/timeout", "5", "/usr/bin/python3", "-I", "-B", "-c", code]))
        channel.shutdown_write()
        with channel.makefile("rb") as stream_file:
            data = stream_file.read(4097)
        if len(data) > 4096 or not data or channel.recv_exit_status() != 0:
            raise ValueError("读取出厂及运行镜像信息失败")
        return json.loads(data)
    finally:
        channel.close()


def read_image(context, stream):
    import httpx

    from .deploy_policy import station_headers
    from .factory_client import _local_url

    robot = context["robot_id"]
    if context.get("tunnel"):
        return read_image_ssh(context["tunnel"], robot, stream)
    with httpx.Client(timeout=22, trust_env=False, follow_redirects=False) as client:
        response = client.post(_local_url(context["station_url"]) + "/api/v1/station/wifi-image",
                               headers=station_headers(context),
                               json=dict(robot_id=robot, relay_url=context["relay_url"], stream_id=stream))
    if response.status_code == 404:
        raise ValueError("工位后台缺少镜像接口，可进入无线测试通过网线 SSH 核验")
    reply = response.json()
    if response.status_code != 200:
        raise ValueError(reply.get("detail") or "镜像读取失败，检查网线后重试")
    if (reply.get("robot_id"), reply.get("stream_id")) != (robot, stream):
        raise ValueError("镜像回执与当前机器人或数据流不一致")
    return reply["environment"]


def _blocked(host):
    """Conditions that prohibit even preparing a measurement."""
    if host.store.free_test:
        return "自由测试不支持无线专项，请打开整机 SN"
    if (host.live_frame or {}).get("source_kind") == "simulated":
        return "模拟来源无法测试无线网络，请连接实机"
    if not host.sn:
        return "请先打开整机 SN"
    if not host.image_session():
        return "等待实机数据，网线连接恢复后自动核验镜像"
    if host.wifi_recording:
        return "机器人正在记录运控，请先结束记录并保存"
    return ""


def can_open(host):
    """Missing automatic metadata may be read in the dialog. Never assume a release or UUID."""
    if _blocked(host):
        return False
    if host.wifi_environment is None and (host.image_reading is None or host.wifi_issue):
        return True
    return bool(selected_image(host))


def eligibility(host):
    """An automatic read is not a board self-test and cannot manufacture RP002 evidence."""
    if reason := _blocked(host):
        return None, reason
    row = host.image_reading if host.wifi_environment is None else None
    session = host.image_session()
    if host.wifi_issue:
        return None, host.wifi_issue
    env = environment_of(row) if row else host.wifi_environment
    if not env:
        return None, "缺少镜像信息，请检查采集连接或运行 RP002"
    version = matching_release(env)
    if not version:
        for key, label in (("image", "出厂"), ("runtime", "运行")):
            fields = env.get(key)
            if not isinstance(fields, dict) or not fields.get("VERSION"):
                return None, f"未读到{label}镜像版本，请核对 RP002"
            if fields.get("BOARD") != "robopi2":
                return None, f"{label}镜像板型不匹配，仅支持 RoboPi2"
            if fields.get("REVISION") != fields["VERSION"]:
                return None, f"{label}镜像的版本与修订号不一致，请核对 RP002"
        if env["image"]["VERSION"] != env["runtime"]["VERSION"]:
            return None, f"出厂版本 {env['image']['VERSION']} 与运行版本 {env['runtime']['VERSION']} 不一致"
        return None, "镜像版本信息异常或核验中发生变化，请重新核验"
    if version != "2.0.5":
        return None, f"当前镜像 {version}，无线专项仅支持 RoboPi2 2.0.5"
    if row and (detected_image(row) != version or row.get("source_kind") != "ros2"
                or row.get("robot_id") != session[1] or not row.get("report_id")):
        return None, "RP002 身份未核实，请重新检查"
    try:
        return image_key(env), ""
    except ValueError:
        return None, "镜像 UUID 缺失或格式无效，请核对 RP002"


def selected_image(host):
    return eligibility(host)[0]


def wired(peer, devices):
    path = route(peer)
    if not any(d["device"] == path["dev"] and d["type"] == "ethernet" for d in devices):
        raise ValueError("请通过网线连接主控，无线链路不能作为管理通道")


def match_client(ap, devices):
    candidates = [d for d in devices if d["type"] == "wifi" and d.get("ssid") == ap["ssid"]
                  and d.get("bssid") == ap["bssid"]]
    if len(candidates) != 1:
        raise ValueError("请选择一张网卡接入指定热点，核对 SSID 和 BSSID")
    client = candidates[0]
    local = checked_ip(client)
    gw = ipaddress.IPv4Interface(ap["addr"])
    if (local.network != gw.network or not 10 <= int(local.ip) - int(gw.network.network_address) <= 100
            or client["dhcp"] != str(gw.ip) or client["gateway"] != str(gw.ip)
            or not MAC.fullmatch(client["mac"]) or client.get("freq_mhz") != ap["freq_mhz"]):
        raise ValueError("DHCP 地址、网关、频率或租约来源与机器人热点不符")
    path = route(str(gw.ip))
    if path["dev"] != client["device"] or path.get("prefsrc") != str(local.ip) or path.get("gateway"):
        raise ValueError("热点路由冲突，请断开其他同网段的无线连接")
    return client


def connected_adapters(ap):
    """Read cached associations only. Do not trigger a scan, join or start a measurement."""
    listing = wifi_device.command(["nmcli", "-t", "-e", "no", "-f", "ACTIVE,DEVICE,BSSID,SSID",
                                   "device", "wifi", "list", "--rescan", "no"], timeout=3)
    matches = set()
    for line in listing.splitlines():
        match = re.fullmatch(r"yes:([a-zA-Z0-9_.-]{1,15}):([0-9a-fA-F:]{17}):(.*)", line)
        if match and match[2].lower() == ap["bssid"].lower() and match[3] == ap["ssid"]:
            matches.add(match[1])
    return sorted(matches)


def adapter_status(ap):
    try:
        devices = connected_adapters(ap)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        number = new_incident()
        logging.getLogger(__name__).exception("Wi-Fi adapter preview incident=%s type=%s", number, type(exc).__name__)
        return f"暂时无法读取电脑网卡（诊断编号 {number}）"
    if not devices:
        return "等待电脑网卡接入"
    if len(devices) > 1:
        return "多张网卡已接入 " + "、".join(devices) + "，请只保留一张"
    device = devices[0]
    path = Path("/sys/class/net", device, "device", "subsystem")
    bus = {"usb": "USB Wi-Fi", "pci": "PCI Wi-Fi"}.get(path.resolve().name, "Wi-Fi")
    return f"电脑已接入机器人热点 · {bus}（{device}）· 尚未测速"


def ping_result(output, count):
    sent = re.search(r"(\d+) packets transmitted, (\d+) received", output)
    rtt = re.search(r"= ([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+) ms", output)
    if not sent or int(sent[1]) != count or int(sent[2]) > count:
        raise ValueError("Ping 采样未完成")
    if int(sent[2]) == 0:
        return dict(sent=count, received=0)
    if not rtt:
        return dict(sent=count, received=int(sent[2]))
    return dict(sent=count, received=int(sent[2]), min_ms=float(rtt[1]), avg_ms=float(rtt[2]),
                max_ms=float(rtt[3]), mdev_ms=float(rtt[4]))


def receiver_rate(output):
    rate = float(json.loads(output)["end"]["sum_received"]["bits_per_second"])
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("未取得接收端吞吐量")
    return round(rate / 1e6, 3)


def measure(link, client, gw, cancel, name, port=None):
    reverse = name == "down"
    if port is not None and (type(port) is not int or not 1024 <= port <= 65535):
        raise ValueError("测速端口无效")
    mode = "load" if port else "idle"
    link.send(f"ping {client['mac']} {client['lease_ip']} {mode}")
    if not link.read(7).get("pinging"):
        raise ValueError("主控没有开始 Ping")
    rate = None
    if port:
        cmd = ["iperf3", "-c", gw, "-p", str(port), "--bind-dev", client["device"],
               "-B", client["lease_ip"], "-J", "-t", "5", "--connect-timeout", "2500"]
        if reverse:
            cmd.append("-R")
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"}, text=True) as proc:
            deadline = time.monotonic() + 13
            while True:
                if cancel.is_set() or time.monotonic() > deadline:
                    proc.kill()
                    raise ValueError("测速取消或超时")
                try:
                    output, _ = proc.communicate(timeout=.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if proc.returncode:
                raise ValueError("iperf3 测量失败，请检查连接、工具版本及网卡绑定权限")
            rate = receiver_rate(output)
    raw = link.read(28 if not port else 12, cancel=cancel)["ping"]
    link.result.setdefault("samples", []).append(dict(mode=name, ping=raw, mbps=rate))
    data = ping_result(raw, 25 if port else 100)
    if port:
        data["mbps"] = rate
    return data


class Link:
    def __init__(self, channel, result):
        self.channel = channel
        self.result = result
        self.buffer = b""
        self.terminal = False
        self.cancel = None

    def send(self, line):
        self.channel.sendall((line + "\n").encode())

    def read(self, seconds, password=None, cancel=None):
        if cancel is None:
            cancel = self.cancel
        deadline = time.monotonic() + seconds
        prompt = b"RP1_WIFI_SUDO:"
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise ValueError("测量已取消")
            if self.buffer.startswith(prompt) or b"\n" + prompt in self.buffer:
                if not password:
                    raise ValueError("主控 sudo 身份核对失败")
                self.buffer = self.buffer.partition(prompt)[2]
                self.send(password)
                password = None
            if b"\n" in self.buffer:
                line, _, self.buffer = self.buffer.partition(b"\n")
                if line.strip() == b"RP1_WIFI_READY":
                    return {"ready": True}
                # Never log sudo or arbitrary process diagnostics.
                if not line.startswith(b"{"):
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("无线测试回执无效")
                if "restored" in value:
                    self.result["restored"] = value["restored"] is True
                if "error" in value:
                    self.terminal = True
                    raise ValueError("主控未完成测试，" + str(value["error"])[:150])
                return value
            if self.channel.recv_ready():
                chunk = self.channel.recv(16384)
                if not chunk or len(self.buffer) + len(chunk) > 65536:
                    raise ValueError("无线回执异常")
                self.buffer += chunk
            elif self.channel.exit_status_ready():
                raise ValueError("主控会话已结束，请检查 sudo 权限和测试环境")
            else:
                time.sleep(.04)
        raise ValueError("等待主控回执超时")

    def start(self, request, password):
        source = "\n".join(Path(m.__file__).read_text() for m in (image_environment, wifi_device, wifi_runner))
        args = ["/usr/bin/python3", "-I", "-B", "-u", "-c", source]
        if request["action"] in ("ap", "sta"):
            args[:0] = ["/usr/bin/sudo", "-k", "-S", "-p", "RP1_WIFI_SUDO:", "--"]
        self.channel.settimeout(5)
        self.channel.set_combine_stderr(True)
        self.channel.exec_command(shlex.join(args))
        if not self.read(12, password).get("ready"):
            raise ValueError("未识别主控无线测试程序")
        if self.cancel is not None and self.cancel.is_set():
            self.terminal = True
            raise ValueError("请求已取消，未开始切换网络")
        self.send(json.dumps(request))
        data = self.read(30)
        self.result.update(robot=data["devices"], settings=data["settings"])
        if request["action"] == "scan":
            self.result["networks"] = data["networks"]

    def finish(self):
        # Cancellation interrupts measurement, never the restoration receipt.
        self.cancel = None
        if not self.channel.exit_status_ready():
            self.channel.shutdown_write()
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            data = self.read(deadline - time.monotonic())
            if data.get("done"):
                return
        raise ValueError("未收到退出回执")


def test_ap(link, peer, since, cancel, confirm, progress):
    data = link.read(32)
    ap = data["ap"]
    result = link.result
    if ap["ssid"] != ap_name(result["sn"]):
        raise ValueError("热点名称与当前样品不一致")
    result.update(ap=ap, start_ms=data["start_ms"], channel_setting=data.get("channel_setting"))
    gw = ap["addr"].split("/")[0]

    def verify():
        devices = inventory()
        wired(peer, devices)
        client = match_client(ap, devices)
        if cancel.is_set():
            raise ValueError("测试已中断")
        link.send("verify " + client["mac"])
        if not link.read(9).get("associated"):
            raise ValueError("主控未确认当前网卡已关联")
        return client

    note = (f"请手动连接 {ap['ssid']}，BSSID {ap['bssid']}，信道 {ap['channel']}。"
            "等待不限时。接入后请点击「已连接，核对并测速」，不会自动测速。")
    progress(note, True)
    next_check = time.monotonic()
    last_status = ""
    retry = ""
    while True:
        if cancel.is_set():
            raise ValueError("已取消等待")
        if not confirm.wait(.2):
            if time.monotonic() >= next_check:
                link.send("keepalive")
                if not link.read(10).get("alive"):
                    raise ValueError("测试热点连接中断")
                status = adapter_status(ap)
                if status != last_status and not confirm.is_set():
                    last_status = status
                    progress(f"{status}。{note}{retry}", True)
                next_check = time.monotonic() + 4
            continue
        confirm.clear()
        progress("核对电脑所选网卡、租约、热点与有线路径…", False)
        if cancel.is_set():
            raise ValueError("已取消等待")
        try:
            client = verify()
        except ValueError as exc:
            if link.terminal or cancel.is_set():
                raise
            retry = f" 核对未通过：{exc}。请调整后再次点击确认。"
            progress(f"{last_status}。{note}{retry}" if last_status else note + retry, True)
            continue
        break
    result.update(client=client, dhcp_ms=dhcp_duration(client["device"], client["lease_ip"], since))
    for name, desc in (("idle", "空载 Ping 100 次"), ("up", "电脑 → 机器人"), ("down", "机器人 → 电脑"),
                       ("recovery", "停压后 Ping 100 次")):
        if cancel.is_set():
            raise ValueError("测试已中断")
        progress(f"{client['device']} · DHCP {client['ipv4']} · {desc}", False)
        port = None
        if name in ("up", "down"):
            link.send("server")
            port = link.read(10)["port"]
        result[name] = measure(link, client, gw, cancel, name, port)
        after = verify()
        if any(after[k] != client[k] for k in ("device", "mac", "ipv4")):
            raise ValueError("测量期间网卡或租约发生变化")


def read_station(context, request, result):
    import httpx

    from .deploy_policy import station_headers
    from .factory_client import _local_url

    with httpx.Client(timeout=45, trust_env=False, follow_redirects=False) as client:
        response = client.post(_local_url(context["station_url"]) + "/api/v1/station/wifi-inventory",
                               headers=station_headers(context),
                               json=dict(robot_id=context["robot_id"], relay_url=context["relay_url"],
                                         image=request["image"], scan=request["action"] == "scan"))
    if response.status_code == 404:
        raise ValueError("工位后台缺少无线读取接口，请输入机器人 SSH 密码后重新读取或搜索")
    reply = response.json()
    if response.status_code != 200:
        raise ValueError(reply.get("detail") or "请核对工位后台版本与网线连接")
    if reply.get("robot_id") != context["robot_id"] or reply.get("image") != request["image"]:
        raise ValueError("扫描结果的机器人或镜像已变化")
    for key in ("pc", "robot", "settings", "networks"):
        if key in reply:
            result[key] = reply[key]


def run(context, request, password, result, cancel, confirm, progress):
    if (not context.get("connected") or context.get("robot_id") != result["robot_id"]
            or any(c in password for c in "\n\r\0") or cancel.is_set()):
        raise ValueError("请核对当前机器人与登录状态")
    tunnel = context.get("tunnel")
    reading = request["action"] in ("inventory", "scan")
    if not tunnel and reading and context.get("station_url") and not password:
        if request.get("image") is None:
            raise ValueError("请先输入机器人 SSH 密码核验镜像")
        return read_station(context, request, result)
    owned = tunnel is None
    if owned:
        known = Path(context["known_hosts"])
        if not known.is_file():
            raise ValueError("请先核对设备 SSH 指纹")
        tunnel = SshTunnel.connect(context["target"], password, known, ssh_port=context.get("ssh_port", 22),
                                   collector_port=context.get("collector_port", 8891))
    channel = None
    try:
        peer = tunnel.transport.getpeername()[0]
        result["pc"] = inventory()
        wired(peer, result["pc"])
        client = FactoryClient(tunnel.url)
        probe = client.probe()
        if (probe["source_kind"] != "ros2" or probe["robot_id"] != result["robot_id"]
                or (result.get("stream_id") and probe.get("stream_id") and result["stream_id"] != probe["stream_id"])
                or cancel.is_set()):
            raise ValueError("SSH 对端身份不一致或会话已变化")
        # A scan or a temporary AP can drop a different workstation's live link.
        # Ask this robot, even if our local page shows another SN or a stale list.
        if request["action"] in ("scan", "sta", "ap"):
            listing = client.list_segments()
            if listing["active_segment_id"] or any(row["state"] == "recording" for row in listing["segments"]):
                raise ValueError("机器人正在记录运控数据，请结束记录并保存后再进行无线扫描或测试")
        if reading and request.get("image") is None:
            # An older station may not implement wifi-image or wifi-inventory. Only
            # read via the bound wired SSH target, checking the live stream twice.
            if not result.get("stream_id"):
                raise ValueError("缺少当前实机数据流，请重新连接")
            env = read_image_ssh(tunnel, result["robot_id"], result["stream_id"])
            key = image_key(env)
            if cancel.is_set():
                raise ValueError("读取已取消")
            request = {**request, "image": key}
            result.update(image=key, environment=env)
        channel = tunnel.transport.open_session(timeout=5)
        link = Link(channel, result)
        link.cancel = cancel
        since = time.monotonic()
        try:
            link.start(request, "" if reading else password)
            if request["action"] in ("inventory", "scan"):
                return
            if request["action"] == "sta":
                data = link.read(48)
                result.update(sta=data["sta"], dhcp_ms=data["dhcp_ms"], connect_ms=data["connect_ms"],
                              gateway_ping=data["gateway_ping"])
                if data["gateway_ping"]:
                    result["gateway"] = ping_result(data["gateway_ping"], 5)
            else:
                test_ap(link, peer, since, cancel, confirm, progress)
        finally:
            progress("等待主控退出并核对原状态…", False)
            if not link.terminal and (not channel.exit_status_ready() or link.buffer or channel.recv_ready()):
                link.finish()
        if not result.get("restored") or cancel.is_set():
            raise ValueError("未确认恢复或本次测试已取消")
    finally:
        if channel:
            channel.close()
        if owned:
            tunnel.close()
