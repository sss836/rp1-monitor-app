"""Native-only, wired SSH control channel and interface-bound wireless measurements."""
import ipaddress
import json
import math
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import image_environment, wifi_device, wifi_runner
from .factory_board_profile import detected_image, environment_of
from .factory_client import FactoryClient
from .ssh_transport import SshTunnel
from .wifi_device import MAC, ap_name, checked_ip, dhcp_duration, image_key, inventory, route


def selected_image(host):
    row = host.image_reading
    session = host.image_session()
    if (not session or host.store.free_test or detected_image(row) != "2.0.5"
            or row.get("source_kind") != "ros2" or row.get("robot_id") != session[1] or not row.get("report_id")):
        return None
    try:
        return image_key(environment_of(row))
    except ValueError:
        return None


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


def ping_result(output, count):
    sent = re.search(r"(\d+) packets transmitted, (\d+) received", output)
    rtt = re.search(r"= ([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+) ms", output)
    if not sent or int(sent[1]) != count or not 0 < int(sent[2]) <= count or not rtt:
        raise ValueError("Ping 无应答或采样未完成")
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

    deadline = time.monotonic() + 95
    note = f"请用电脑系统设置手动连接 {ap['ssid']}，BSSID {ap['bssid']}，信道 {ap['channel']}。95 秒内点击核对。"
    progress(note, True)
    while time.monotonic() < deadline:
        if cancel.is_set():
            raise ValueError("已取消等待")
        if not confirm.wait(.2):
            continue
        confirm.clear()
        try:
            client = verify()
        except ValueError as exc:
            progress(f"{exc}。请核对 {ap['ssid']} 后重试。", True)
            continue
        break
    else:
        raise ValueError("等待人工接入超时")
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
    if not tunnel and request["action"] in ("inventory", "scan") and context.get("station_url"):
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
        channel = tunnel.transport.open_session(timeout=5)
        link = Link(channel, result)
        link.cancel = cancel
        since = time.monotonic()
        try:
            link.start(request, password)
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
