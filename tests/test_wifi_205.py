"""All addresses, credentials, releases and readings here are synthetic, no wireless I/O."""
import io
import json
import subprocess
import threading
import time
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PySide6.QtWidgets import QApplication, QLineEdit

from rp1_monitor import wifi_device as device
from rp1_monitor import wifi_runner as robot
from rp1_monitor import wifi_session as session
from rp1_monitor.desktop_factory import FactoryPanel
from rp1_monitor.desktop_wifi import WifiDialog
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.factory_test_catalog import test_catalog as catalog
from rp1_monitor.station import WifiInventoryRequest
from rp1_monitor.wifi_results import summary


def env(version="2.0.5"):
    release = dict(BOARD="robopi2", VERSION=version, REVISION=version,
                   BUILD_REPOSITORY_COMMIT="synthetic", VENDOR="robo-os")
    return dict(image=dict(release, IMAGE_UUID=str(uuid4())), runtime=release)


def reading(version="2.0.5"):
    value = env(version)
    return dict(robot_id="fixture", source_kind="ros2", report_id="synthetic", result="needs_review",
                details=dict(snapshot=value["image"]), factory_observations=dict(environment=value))


@pytest.mark.parametrize("version", ["2.0.3", "2.0.4", "2.0.50", "2.0.6", "2.1.5", "2.0.5-dev", ""])
def test_robot_refuses_other_images_before_commands(monkeypatch, version):
    monkeypatch.setattr(robot, "identity", lambda: env(version))
    monkeypatch.setattr(robot, "command", lambda *a, **kw: pytest.fail("command sent before gate"))
    for action in ("sta", "ap", "inventory", "scan"):
        with pytest.raises(ValueError):
            robot.check_target(dict(action=action, image=device.image_key(env())))


def test_mismatch_no_uuid_and_new_board_fail_closed(monkeypatch):
    for field, replacement in (("REVISION", "2.0.4"), ("VERSION", "2.0.3"), ("duplicate", ["IMAGE_UUID"]),
                               ("BOARD", "other"), ("IMAGE_UUID", "")):
        e = env()
        e["image"][field] = replacement
        with pytest.raises(ValueError):
            device.image_key(e)
    monkeypatch.setattr(robot, "identity", env)
    with pytest.raises(ValueError, match="镜像已变化"):
        robot.check_target(dict(action="scan", image=device.image_key(env())))
    assert device.image_key(env("27.02.0-trunk-2.0.5"))["version"].endswith("-2.0.5")
    assert len(catalog()) == 13 and len(catalog(28, wifi=True)) == 15


def test_ap_name_and_data():
    assert device.ap_name("R1") == "RP1-R1"
    assert device.ap_name("rp1-Example-01") == "rp1-Example-01"
    assert device.ap_name("RP1-Sample") == "RP1-Sample"
    assert len(device.ap_name("中" * 31).encode()) <= 32
    assert device.ap_name("X" * 32 + "1") != device.ap_name("X" * 32 + "2")
    with pytest.raises(ValueError):
        device.ap_name("a\nb")
    info = "addr 02:00:01:00:00:00\nssid RP1-X\ntype AP\nchannel 6 (2437 MHz), width: 20 MHz"
    assert robot.ap_details("RP1-X", info, "192.168.60.1/24")["freq_mhz"] == 2437
    with pytest.raises(ValueError):
        robot.ap_details("RP1-Y", info, "192.168.60.1/24")


def test_scan_robot_only_dedup_keep_colons_and_sort(monkeypatch):
    def fake(args, **kwargs):
        assert "wlan0" in args and args[-2:] == ["--rescan", "yes"]
        return ("5220 MHz:40:WPA2:Test:5\n5745 MHz:86:WPA2 WPA3:Test:5\n"
                "2437 MHz:70:WPA2 802.1X:office\n2412 MHz:50::\n2412 MHz:12::open\n")
    monkeypatch.setattr(robot, "command", fake)
    networks = robot.scan_networks()
    assert [n["ssid"] for n in networks] == ["Test:5", "office", "open"]
    assert [n["supported"] for n in networks] == [True, False, False]
    assert networks[0]["freq"] == 5745
    with pytest.raises(ValueError):
        WifiInventoryRequest(robot_id="fixture", relay_url="http://127.0.0.1", scan=True,
                             image=device.image_key(env()), action="sta")


def test_dhcp_timing_matches_current_interface_only(monkeypatch):
    log = ("[  7.121000] x dhcp4 (usb0): activation: beginning transaction\n"
           "[  7.150000] x dhcp4 (usb0): state changed new lease, address=192.168.60.55, acd pending\n"
           "[  7.410000] x dhcp4 (usb0): state changed new lease, address=192.168.60.55\n")
    monkeypatch.setattr(device, "command", lambda *a, **kw: log)
    assert device.dhcp_duration("usb0", "192.168.60.55", 7) == 289
    assert device.dhcp_duration("usb0", "192.168.60.55", 8) is None
    assert device.dhcp_duration("usb0", "192.168.60.5", 7) is None
    assert device.dhcp_duration("int0", "192.168.60.55", 7) is None


def test_route_lease_and_wrong_ap_fail_closed(monkeypatch):
    ap = dict(ssid="RP1-X", addr="192.168.60.1/24", bssid="02:00:00:00:00:01", freq_mhz=2437)
    client = dict(**ap, type="wifi", device="usb0", ipv4="192.168.60.54/24", lease_ip="192.168.60.54",
                  mac="02:00:00:00:00:02", gateway="192.168.60.1", dhcp="192.168.60.1")
    monkeypatch.setattr(session, "route", lambda ip: dict(dev="usb0", prefsrc="192.168.60.54"))
    assert session.match_client(ap, [client]) == client
    for change in (dict(dhcp=""), dict(gateway=""), dict(bssid="02:00:00:00:00:03"),
                   dict(lease_ip="192.168.60.53"), dict(type="ethernet"), dict(device="other")):
        with pytest.raises(ValueError):
            session.match_client(ap, [{**client, **change}])
    with pytest.raises(ValueError):
        session.match_client(ap, [client, client])
    with pytest.raises(ValueError):
        session.wired("192.168.60.1", [client])


def test_partial_loss_preserved():
    line = "25 packets transmitted, 22 received, 12% packet loss\nrtt min/avg/max/mdev = 0.9/142/795.2/110 ms, pipe 4"
    obs = session.ping_result(line, 25)
    assert obs["received"] == 22 and obs["max_ms"] == 795.2
    assert "12.0%" in summary(dict(up=dict(**obs, mbps=75)))
    with pytest.raises(ValueError):
        session.ping_result(line, 100)
    assert session.receiver_rate('{"end":{"sum_received":{"bits_per_second":2300000}}}') == 2.3


def test_history_report_guard_and_no_credentials(tmp_path):
    e = env()
    record = dict(code="SYS-015", status="未完成", sn="SYNTH", robot_id="fixture", source_kind="ros2",
                  environment=e, image=device.image_key(e), restored=True)
    with closing(FactoryStore(tmp_path)) as store:
        store.save_wifi(record)
        store.save_wifi(dict(record, status="已中断"))
        assert [r["status"] for r in store.wifi_history("SYNTH")] == ["已中断", "未完成"]
        for change in (dict(robot_id="other"), dict(secret="fixture"), dict(source_kind="simulated")):
            with pytest.raises(ValueError):
                store.save_wifi({**record, **change})
        assert store.wifi_history("different") == []
        report = store.export_test_report("SYNTH", tmp_path).read_text()
        assert "2.0.5 无线专项" in report and "已中断" in report
        assert "SYS-015" not in [r["case_code"] for r in store.report_rows("SYNTH")]


def test_cancel_always_closes_and_awaits_restoration(monkeypatch):
    state = []
    channel = SimpleNamespace(close=lambda: state.append("closed"), exit_status_ready=lambda: False)
    tunnel = SimpleNamespace(transport=SimpleNamespace(getpeername=lambda: ("192.0.2.1", 22),
                             open_session=lambda **kw: channel), url="http://127.0.0.1")
    monkeypatch.setattr(session, "FactoryClient", lambda url: SimpleNamespace(
        probe=lambda: dict(robot_id="fixture", source_kind="ros2"),
        list_segments=lambda: dict(active_segment_id=None, segments=[])))
    monkeypatch.setattr(session, "inventory", lambda: [])
    monkeypatch.setattr(session, "wired", lambda *a: None)
    monkeypatch.setattr(session.Link, "start", lambda *a: state.append("start"))
    monkeypatch.setattr(session.Link, "finish", lambda *a: state.append("finish"))

    def interrupted(*args):
        raise ValueError("取消")
    monkeypatch.setattr(session, "test_ap", interrupted)
    with pytest.raises(ValueError, match="取消"):
        session.run(dict(connected=True, robot_id="fixture", tunnel=tunnel), dict(action="ap"), "",
                    dict(robot_id="fixture"), threading.Event(), threading.Event(), lambda *a: None)
    assert state == ["start", "finish", "closed"]


def test_native_entry_scan_select_password_and_disable_on_disconnect(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path)
    panel.activate_sn("SYNTH")
    panel.set_frame(dict(source_kind="ros2", stream_id="A", robot_id="fixture"))
    seen = []
    dialog = None

    def execute(context, request, password, result, *args):
        seen.append(request["action"])
        if request["action"] == "scan":
            assert not password
            result["networks"] = [dict(ssid="test:net", freq=5745, signal=77, security="WPA2", supported=True)]
        else:
            assert request["ssid"] == "test:net" and request["secret"] == "mock-only"
            result.update(sta=dict(device="wlan0"), dhcp_ms=None, connect_ms=501, restored=True)

    def wait():
        deadline = time.monotonic() + 4
        while dialog.worker and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert dialog.worker is None

    try:
        w = panel.workbench
        for code in ("SYS-014", "SYS-015"):
            item = w.case_items[code]
            assert not item.isHidden() and not item.isDisabled() and item.text(1) == "未测" and item.toolTip(0)
        for v in ("2.0.3", "2.0.4", "2.0.6"):
            panel.bind_image(panel.image_session(), reading(v))
            assert not panel.select_case("SYS-015") and w.case_items["SYS-014"].isDisabled()
            assert not w.case_items["SYS-015"].isHidden() and v in w.wifi_note.text()
        panel.bind_image(panel.image_session(), reading())
        assert panel.select_case("SYS-014") and not w.case_items["SYS-015"].isHidden()
        monkeypatch.setattr(panel, "validate_motor_maintenance_context", lambda ctx: None)
        monkeypatch.setattr(session, "run", execute)
        dialog = WifiDialog(panel, "SYS-014")
        wait()
        assert seen == ["scan"] and dialog.ssid.currentIndex() == -1
        assert dialog.secret.echoMode() == QLineEdit.EchoMode.Password
        dialog.ssid.setCurrentIndex(0)
        dialog.secret.setText("mock-only")
        dialog.password.setText("mock-sudo")
        dialog.begin.click()
        wait()
        assert seen == ["scan", "sta"]
        assert not dialog.secret.text() and not dialog.password.text()
        assert "mock" not in str(panel.store.wifi_history(panel.sn))
        assert len(panel.store.wifi_history(panel.sn)) == 1
        panel.mark_disconnected()
        assert w.current_code == "SYS-001" and w.case_items["SYS-014"].isDisabled()
        assert not w.case_items["SYS-014"].isHidden() and "网线" in w.wifi_note.text()
    finally:
        if dialog:
            dialog.reject()
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_scan_station_uses_only_native_read_and_rejects_control(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from rp1_monitor.deploy_policy import station_headers
    from rp1_monitor.station import create_station_app

    directory = tmp_path / "station"
    app = create_station_app(directory)
    context = dict(station_token_file=directory / "viewer-token.txt")
    headers = station_headers(context)
    body = dict(robot_id="R1", relay_url="http://127.0.0.1:9305", scan=True, image=device.image_key(env()))
    path = "/api/v1/station/wifi-inventory"
    conn = SimpleNamespace(tunnel=object())
    app.state.station.connections["R1"] = conn
    monkeypatch.setattr(app.state.station, "_authenticated_connection", lambda *a: conn)
    calls = []

    def read(context, request, password, data, *args):
        calls.append((request, password))
        assert context["tunnel"] is conn.tunnel
        data["networks"] = []

    monkeypatch.setattr(session, "run", read)
    client = TestClient(app, base_url="http://127.0.0.1:18980")
    assert client.post(path, json=body).status_code == 403
    assert client.post(path, headers={**headers, "Origin": "http://127.0.0.1:18980"}, json=body).status_code == 403
    assert client.post(path, headers=headers, json={**body, "action": "ap"}).status_code == 422
    assert client.post(path, headers=headers, json=body).json()["networks"] == []
    assert calls == [(dict(action="scan", image=body["image"]), "")]
    path = "/api/v1/station/wifi-image"
    query = dict(robot_id="R1", relay_url=body["relay_url"], stream_id="A")
    value = env()

    def identify(tunnel, robot_id, stream):
        assert tunnel is conn.tunnel and (robot_id, stream) == ("R1", "A")
        return value

    monkeypatch.setattr(session, "read_image_ssh", identify)
    assert client.post(path, json=query).status_code == 403
    assert client.post(path, headers={**headers, "Origin": "http://127.0.0.1:18980"}, json=query).status_code == 403
    assert client.post(path, headers=headers, json={**query, "action": "ap"}).status_code == 422
    assert client.post(path, headers=headers, json=query).json() == dict(robot_id="R1", stream_id="A", environment=value)
    app.state.station.connections.clear()


@pytest.mark.parametrize("action", ["scan", "sta", "ap"])
def test_active_recording_blocks_wifi_changes_before_ssh_command(monkeypatch, action):
    tunnel = SimpleNamespace(url="http://127.0.0.1", transport=SimpleNamespace(
        getpeername=lambda: ("192.0.2.1", 22),
        open_session=lambda **kw: pytest.fail("must not change the radio during motion")))
    monkeypatch.setattr(session, "inventory", lambda: [])
    monkeypatch.setattr(session, "wired", lambda *a: None)
    monkeypatch.setattr(session, "FactoryClient", lambda url: SimpleNamespace(
        probe=lambda: dict(robot_id="fixture", source_kind="ros2"),
        list_segments=lambda: dict(active_segment_id="other-sn", segments=[])))
    with pytest.raises(ValueError, match="正在记录运控"):
        session.run(dict(connected=True, robot_id="fixture", tunnel=tunnel), dict(action=action), "",
                    dict(robot_id="fixture"), threading.Event(), threading.Event(), lambda *a: None)


def test_preview_uses_only_active_exact_ap_without_rescan(monkeypatch):
    ap = dict(ssid="RP1-SYNTH", bssid="02:00:00:00:00:ab")

    def listing(args, **kw):
        assert args == ["nmcli", "-t", "-e", "no", "-f", "ACTIVE,DEVICE,BSSID,SSID",
                        "device", "wifi", "list", "--rescan", "no"]
        return ("yes:wlp1s0:02:00:00:00:00:AC:RP1-SYNTH\n"
                "no:wlan0:02:00:00:00:00:AB:RP1-SYNTH\n"
                "yes:wlx000000000002:02:00:00:00:00:AB:RP1-SYNTH\n"
                "yes:wlan1:02:00:00:00:00:AB:RP1-OTHER\n")
    monkeypatch.setattr(device, "command", listing)
    assert session.connected_adapters(ap) == ["wlx000000000002"]
    assert "wlx000000000002" in session.adapter_status(ap)


@pytest.mark.parametrize("stop", [False, True])
def test_ap_wait_beyond_old_limits_no_implicit_measurement(monkeypatch, stop):
    ap = dict(ssid="RP1-SYNTH", bssid="02:00:00:00:00:01", addr="192.168.60.1/24", channel=6)
    pc = dict(device="usb0", mac="02:00:00:00:00:02", ipv4="192.168.60.55/24", lease_ip="192.168.60.55")
    clock, sent, notices, tests = [0], [], [], []
    cancel = threading.Event()
    link = SimpleNamespace(result=dict(sn="SYNTH"), terminal=False, send=sent.append)

    def read(seconds):
        if not sent:
            return dict(ap=ap, start_ms=50)
        if sent[-1] == "keepalive":
            return dict(alive=True)
        if sent[-1].startswith("verify "):
            return dict(associated=clock[0] > 401)
        assert sent[-1] == "server"
        return dict(port=10100)
    link.read = read

    def waiting(delay):
        clock[0] += 1
        assert clock[0] <= 502
        if clock[0] == 401:
            assert len(sent) > 70 and set(sent) == {"keepalive"} and not tests
            assert any("usb0" in note for note in notices)
            if stop:
                cancel.set()
                return False
            return True  # first click fails the association check
        if clock[0] == 501:
            assert not tests and len([msg for msg in sent if msg.startswith("verify ")]) == 1
            assert any("再次点击" in note for note in notices)
            return True
        return False
    confirm = SimpleNamespace(wait=waiting, clear=lambda: None, is_set=lambda: False)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(session, "connected_adapters", lambda ap: ["usb0"])
    monkeypatch.setattr(session, "inventory", lambda: [pc])
    monkeypatch.setattr(session, "wired", lambda *a: None)
    monkeypatch.setattr(session, "match_client", lambda ap, rows: rows[0])
    monkeypatch.setattr(session, "dhcp_duration", lambda *a: None)
    monkeypatch.setattr(session, "measure", lambda link, client, gw, cancel, name, port: tests.append(name))
    args = (link, "192.0.2.1", 0, cancel, confirm, lambda note, wait: notices.append(note))
    if stop:
        with pytest.raises(ValueError, match="已取消"):
            session.test_ap(*args)
        assert not tests and set(sent) == {"keepalive"}
    else:
        session.test_ap(*args)
        assert tests == ["idle", "up", "down", "recovery"] and link.result["client"] == pc


def test_cancel_does_not_discard_restore_receipt():
    closed = []
    channel = SimpleNamespace(exit_status_ready=lambda: False, shutdown_write=lambda: closed.append(True))
    link = session.Link(channel, {})
    link.buffer = b'{"alive":true}\n{"restored":true}\n{"done":true}\n'
    link.cancel = threading.Event()
    link.cancel.set()
    with pytest.raises(ValueError, match="取消"):
        link.read(1)
    link.finish()
    assert closed == [True] and link.result == {"restored": True}


def test_robot_heartbeat_eof_and_control_loss(monkeypatch):
    replies = []
    lease = io.BytesIO()
    monkeypatch.setattr(robot, "emit", lambda **kw: replies.append(kw))
    monkeypatch.setattr(robot, "sys", SimpleNamespace(stdin=io.StringIO("keepalive\n" * 150)))
    monkeypatch.setattr(robot, "select", SimpleNamespace(select=lambda *a: ([1], [], [])))
    robot.wait_client({}, lease)
    assert replies == [dict(alive=True)] * 150 and lease.getvalue() == b"alive\n" * 150
    monkeypatch.setattr(robot.select, "select", lambda *a: ([], [], []))
    with pytest.raises(ValueError, match="通信中断"):
        robot.wait_client({}, lease)


@pytest.mark.parametrize("disconnected", [False, True])
def test_ap_service_stops_on_pipe_close_or_silence(tmp_path, disconnected):
    # Exercise the real shell loop with a synthetic service and a shorter idle timeout.
    fake = tmp_path / "service"
    fake.write_text('#!/bin/sh\necho "$1" >> "$0.log"\n')
    fake.chmod(0o700)
    script = robot.AP_SCRIPT.replace("/opt/roboparty/bin/robopi-wifi-ap", str(fake)).replace("-t 75", "-t 0.4")
    with subprocess.Popen(["/bin/bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        assert proc.stdout.readline() == b"READY\n"
        for _ in range(5):
            proc.stdin.write(b"alive\n")
            proc.stdin.flush()
            time.sleep(.1)
            assert proc.poll() is None
        if not disconnected:
            proc.stdin.close()
        assert proc.wait(timeout=3) == 0
    assert (tmp_path / "service.log").read_text().splitlines() == ["start", "stop"]


def spin_until(app, predicate):
    deadline = time.monotonic() + 4
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert predicate()


def test_automatic_image_recheck_rejects_stale_result_even_same_stream(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path)
    frame = dict(source_kind="ros2", stream_id="A", robot_id="fixture")
    ctx = dict(connected=True, robot_id="fixture", relay_url="http://127.0.0.1", target="fixture@192.0.2.1")
    calls, gate = [], threading.Event()
    values = [env(), env("2.0.4"), env()]
    monkeypatch.setattr(panel, "motor_maintenance_context", lambda: ctx)

    def identify(context, stream):
        assert context == ctx
        calls.append(stream)
        if len(calls) == 1:
            assert gate.wait(3)
        return values[len(calls) - 1]

    monkeypatch.setattr(session, "read_image", identify)
    try:
        panel.activate_sn("SYNTH")
        item = panel.workbench.case_items["SYS-015"]
        assert item.isDisabled() and not item.isHidden()
        panel.set_frame(frame)
        spin_until(app, lambda: bool(calls))
        panel.mark_disconnected()
        panel.set_frame(frame)
        gate.set()
        spin_until(app, lambda: panel._wifi_worker is None)
        assert not item.isDisabled() and panel.wifi_environment is None
        spin_until(app, lambda: panel.wifi_environment == values[1])
        assert item.isDisabled() and "2.0.4" in item.toolTip(0)
        panel.set_frame({**frame, "upload": {"collector_connected": False}})
        assert item.isDisabled() and panel.wifi_environment is None
        panel.set_frame(frame)
        spin_until(app, lambda: panel.wifi_environment == values[2] and panel._wifi_worker is None)
        assert calls == ["A"] * 3 and panel.image_reading is None and panel.wifi_report_id is None
        assert session.selected_image(panel) == device.image_key(values[2])
        assert panel.store.db.execute("SELECT COUNT(*) FROM board_evidence").fetchone()[0] == 0
        assert panel.select_case("SYS-015")
        panel.set_frame(dict(frame, source_kind="simulated"))
        assert item.isDisabled() and not item.isHidden() and "模拟" in item.toolTip(0)
    finally:
        gate.set()
        spin_until(app, lambda: panel._wifi_worker is None)
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_ssh_image_read_is_scoped_read_only_and_closes(monkeypatch):
    calls = []
    value = env()
    channel = SimpleNamespace(settimeout=lambda t: None, exec_command=calls.append, shutdown_write=lambda: None,
                              makefile=lambda mode: io.BytesIO(json.dumps(value).encode()), recv_exit_status=lambda: 0,
                              close=lambda: calls.append("closed"))
    tunnel = SimpleNamespace(url="http://127.0.0.1", transport=SimpleNamespace(
        getpeername=lambda: ("192.0.2.1", 22), open_session=lambda **kw: channel))
    monkeypatch.setattr(session, "route", lambda ip: dict(dev="eth0"))
    monkeypatch.setattr(device, "device_info", lambda name: dict(device=name, type="ethernet"))
    monkeypatch.setattr(session, "FactoryClient", lambda *a, **kw: SimpleNamespace(
        probe=lambda: dict(robot_id="fixture", source_kind="ros2", stream_id="A")))
    with pytest.raises(ValueError, match="采集身份"):
        session.read_image_ssh(tunnel, "fixture", "B")
    assert not calls
    assert session.read_image_ssh(tunnel, "fixture", "A") == value
    assert calls[-1] == "closed" and "sudo" not in calls[0] and "print(json.dumps(identity()))" in calls[0]


@pytest.mark.parametrize("action", ["confirm", "cancel", "lost"])
def test_ap_buttons_and_disconnect_only_confirm_allows_traffic(tmp_path, monkeypatch, action):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path)
    panel.activate_sn("SYNTH")
    panel.set_frame(dict(source_kind="ros2", stream_id="A", robot_id="fixture"))
    panel.bind_image(panel.image_session(), reading())
    monkeypatch.setattr(panel, "validate_motor_maintenance_context", lambda ctx: None)
    measured = []

    def execute(context, request, password, result, cancel, confirm, progress):
        assert request["action"] == "ap"
        progress("电脑已接入机器人热点 · USB Wi-Fi（usb0）· 尚未测速", True)
        try:
            deadline = time.monotonic() + 3
            while not cancel.is_set() and time.monotonic() < deadline:
                if confirm.wait(.01) and not cancel.is_set():
                    measured.append("usb0")
                    return
        finally:
            result["restored"] = True

    monkeypatch.setattr(session, "run", execute)
    dialog = WifiDialog(panel, "SYS-015")
    try:
        dialog.password.setText("synthetic")
        dialog.begin.click()
        spin_until(app, lambda: not dialog.verify.isHidden())
        assert "usb0" in dialog.message.text() and not measured
        assert dialog.close_button.text() == "取消测试"
        assert dialog.verify.text() == "已连接，核对并测速"
        if action == "lost":
            panel.mark_disconnected()
        elif action == "cancel":
            dialog.close_button.click()
        else:
            dialog.verify.click()
        spin_until(app, lambda: dialog.worker is None)
        assert measured == (["usb0"] if action == "confirm" else [])
        row, = panel.store.wifi_history("SYNTH")
        assert row["restored"] is True
        if action != "confirm":
            assert row["status"] == "已中断"
        assert dialog.close_button.text() == "关闭"
    finally:
        dialog.reject()
        spin_until(app, lambda: dialog.worker is None)
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_auto_image_links_only_exact_existing_report(tmp_path):
    row = dict(reading(), report_id=str(uuid4()), id="RP002", message="fixture",
               created_at="2026-12-18T00:00:00+00:00", tui_version="synthetic")
    key = device.image_key(row["factory_observations"]["environment"])
    with closing(FactoryStore(tmp_path)) as store:
        store.save_board_snapshot("SYNTH", "fixture", "ros2", {"RP002": row})
        assert store.wifi_report_id("SYNTH", "fixture", key) == row["report_id"]
        assert store.wifi_report_id("SYNTH", "other", key) is None
        assert store.wifi_report_id("SYNTH", "fixture", dict(key, uuid=str(uuid4()))) is None
        assert store.wifi_report_id("OTHER", "fixture", key) is None


def test_report_relinks_originals_after_self_check_without_rewriting_source(tmp_path):
    from rp1_monitor import ledger_sync
    from rp1_monitor.inspection import collect

    row = dict(reading(), report_id=str(uuid4()), id="RP002", message="fixture",
               created_at="2026-12-17T00:00:00+00:00", tui_version="synthetic")
    environment = row["factory_observations"]["environment"]
    data = dict(sn="SYNTH", robot_id="fixture", source_kind="ros2", environment=environment,
                image=device.image_key(environment), status="已测量", restored=True, sta=dict(ssid="PRIVATE"))
    with closing(FactoryStore(tmp_path)) as store:
        def assess(report):
            store.save_board_snapshot("SYNTH", "fixture", "ros2", {"RP002": report}, batch_id=str(uuid4()))

        def inspection(**options):
            return collect(store.db, "SYNTH", store.report_rows("SYNTH"), **options)

        assess(row)
        link = dict(sent=100, received=100)
        store.save_wifi(dict(data, code="SYS-014", gateway=link, report_id=row["report_id"]))
        store.save_wifi(dict(data, code="SYS-015", idle=link, up=link, down=link, recovery=link))
        assert len(inspection(legacy=True)["measurements"]) == 1
        originals = store.wifi_history("SYNTH")
        new = dict(row, report_id=str(uuid4()))
        assess(new)
        result = inspection()
        assert result["report_id"] == new["report_id"]
        assert {r["report_id"] for r in result["measurements"]} == {row["report_id"], None}
        assert {r["verdict"] for r in result["measurements"]} == {"通过"}
        assert inspection(legacy=True)["measurements"] == []
        html = store.export_test_report("SYNTH", tmp_path).read_text()
        assert "同镜像历史" in html and "SYS-014" in html and "SYS-015" in html
        assert "独立于整机必测结论" not in html and "PRIVATE" not in html
        assert store.wifi_history("SYNTH") == originals
        store.save_wifi(dict(data, code="SYS-014", gateway=dict(sent=5, received=3), status="有丢包"))
        assert inspection()["measurements"][0]["verdict"] == "不通过"
        store.save_wifi(dict(data, code="SYS-015", status="已中断", restored=False))
        assert inspection()["measurements"][0]["verdict"] == "已中断"
        html = store.export_test_report("SYNTH", tmp_path).read_text()
        live = html.split("无线专项 · 当前结果")[1].split("</table>")[0]
        assert "不通过" in live and "已中断" in live and "<td>通过</td>" not in live
        assert "<td>通过</td>" in html.split("无线专项 · 实测记录")[1]
        for change in (dict(IMAGE_UUID=str(uuid4())), dict(BUILD_REPOSITORY_COMMIT="other")):
            other = dict(environment, image=dict(environment["image"], **change))
            assess(dict(row, report_id=str(uuid4()), factory_observations=dict(environment=other)))
            assert not inspection()["measurements"]
        assess(new)
        ledger_sync.ensure(store)
        ledger_sync.remember_cycle(store, "SYNTH", "SYNTH#2", "OPEN", "2099-01-01T00:00:00+00:00")
        assert not inspection()["measurements"] and len(store.wifi_history("SYNTH")) == 4


@pytest.mark.parametrize("code", ["SYS-014", "SYS-015"])
def test_missing_station_image_endpoint_keeps_entry_and_allows_wired_read(tmp_path, monkeypatch, code):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path)
    panel.activate_sn("SYNTH")
    panel.set_frame(dict(source_kind="ros2", stream_id="A", robot_id="fixture"))
    panel._wifi_timer.stop()
    panel.wifi_issue = "镜像核验失败，工位后台缺少镜像接口"
    panel.workbench.show_environment()
    context = dict(connected=True, robot_id="fixture", station_url="http://127.0.0.1",
                   relay_url="http://127.0.0.1", known_hosts=tmp_path / "hosts", target="fixture@192.0.2.1")
    context["known_hosts"].touch()
    monkeypatch.setattr(panel, "motor_maintenance_context", lambda: context)
    events = []
    image = env()
    channel = SimpleNamespace(close=lambda: events.append("closed"), exit_status_ready=lambda: True,
                              recv_ready=lambda: False)
    tunnel = SimpleNamespace(transport=SimpleNamespace(getpeername=lambda: ("192.0.2.1", 22),
                             open_session=lambda **kw: channel), url="http://127.0.0.1",
                             close=lambda: events.append("tunnel closed"))

    def connect(target, password, known_hosts, **kwargs):
        assert target == context["target"] and known_hosts == context["known_hosts"] and password == "mock"
        events.append("ssh")
        return tunnel

    def read(t, robot_id, stream):
        assert t is tunnel and (robot_id, stream) == ("fixture", "A")
        events.append("read")
        return image

    def start(link, request, password):
        assert not password and request["image"] == device.image_key(image)
        events.append(request["action"])
        if request["action"] == "scan":
            link.result["networks"] = [dict(ssid="test", signal=77, freq=2412, security="WPA2", supported=True)]

    monkeypatch.setattr(session.SshTunnel, "connect", connect)
    monkeypatch.setattr(session, "read_image_ssh", read)
    monkeypatch.setattr(session, "inventory", lambda: [])
    monkeypatch.setattr(session, "wired", lambda *args: events.append("wired"))
    monkeypatch.setattr(session, "FactoryClient", lambda url: SimpleNamespace(
        probe=lambda: dict(robot_id="fixture", source_kind="ros2", stream_id="A"),
        list_segments=lambda: dict(active_segment_id=None, segments=[])))
    monkeypatch.setattr(session.Link, "start", start)
    monkeypatch.setattr(session, "read_station", lambda *args: pytest.fail("old station endpoint unavailable"))
    dialog = None
    try:
        assert panel.select_case(code)
        assert panel.workbench.case_items[code].text(1) == "未测"
        dialog = WifiDialog(panel, code)
        assert not dialog.worker and not dialog.begin.isEnabled() and session.selected_image(panel) is None
        assert not panel.store.wifi_history("SYNTH")
        dialog.password.setText("mock")
        (dialog.rescan if dialog.sta else dialog.inspect).click()
        spin_until(app, lambda: dialog.worker is None)
        assert events == ["ssh", "wired", "read", "scan" if dialog.sta else "inventory", "closed", "tunnel closed"]
        assert dialog.image == session.selected_image(panel) == device.image_key(image)
        assert not panel.wifi_issue and panel.wifi_report_id is None and panel.image_reading is None
        assert panel.workbench.case_items[code].text(1) == "未测" and not panel.store.wifi_history("SYNTH")
        if dialog.sta:
            assert dialog.ssid.count() == 1
            dialog.ssid.setCurrentIndex(0)
        assert dialog.begin.isEnabled()
        panel.wifi_recording = True
        panel.workbench.show_environment()
        assert panel.workbench.case_items[code].isDisabled()
    finally:
        if dialog:
            dialog.reject()
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_missing_metadata_never_invents_image_or_runs_with_wrong_release(monkeypatch):
    tunnel = SimpleNamespace(url="http://127.0.0.1", transport=SimpleNamespace(
        getpeername=lambda: ("192.0.2.1", 22),
        open_session=lambda **kw: pytest.fail("wrong image was accepted")))
    monkeypatch.setattr(session, "read_image_ssh", lambda *args: env("2.0.4"))
    monkeypatch.setattr(session, "inventory", lambda: [])
    monkeypatch.setattr(session, "wired", lambda *args: None)
    monkeypatch.setattr(session, "FactoryClient", lambda url: SimpleNamespace(
        probe=lambda: dict(robot_id="fixture", source_kind="ros2", stream_id="A"),
        list_segments=lambda: dict(active_segment_id=None, segments=[])))
    data = dict(robot_id="fixture", stream_id="A")
    with pytest.raises(ValueError, match="2.0.5"):
        session.run(dict(connected=True, robot_id="fixture", tunnel=tunnel), dict(action="scan", image=None),
                    "", data, threading.Event(), threading.Event(), lambda *args: None)
    assert "image" not in data


@pytest.mark.parametrize(("sent", "received", "expected"), [
    (5, 5, "通过"), (5, 4, "不通过"), (5, 0, "不通过"),
    (100, 95, "通过"), (100, 94, "不通过"), (10000, 9499, "不通过"),
    (0, 0, "待复核"), (5, 6, "待复核"), (5, None, "待复核"),
])
def test_gateway_reply_threshold(sent, received, expected):
    from rp1_monitor.wifi_results import verdict

    record = dict(code="SYS-014", status="有丢包", restored=True,
                  gateway=dict(sent=sent, received=received, avg_ms=850))
    assert verdict(record) == expected
    assert verdict(dict(record, error="lost")) == "未完成"
    assert verdict(dict(record, restored=False)) == "未完成"
    assert verdict(dict(record, status="已中断")) == "已中断"
    assert verdict(dict(record, source_kind="simulated")) != "通过"
    assert session.ping_result("5 packets transmitted, 0 received, 100% packet loss", 5) == dict(sent=5, received=0)


@pytest.mark.parametrize("stage", ["idle", "up", "down", "recovery"])
def test_ap_each_stage_must_meet_threshold(stage):
    from rp1_monitor.wifi_results import outcome, verdict

    record = dict(code="SYS-015", status="有丢包", restored=True,
                  idle=dict(sent=100, received=95), recovery=dict(sent=100, received=95),
                  up=dict(sent=25, received=24, mbps=.05), down=dict(sent=25, received=24, mbps=.01))
    assert outcome(record) == "通过（有丢包）"
    record[stage]["received"] -= 1
    assert verdict(record) == "不通过"
    record.pop(stage)
    assert verdict(record) == "待复核"


def test_workbench_keeps_history_on_reconnect_and_separates_changed_images(tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path)
    frame = dict(source_kind="ros2", stream_id="A", robot_id="fixture")
    try:
        panel.activate_sn("SYNTH")
        panel.set_frame(frame)
        first = reading()
        panel.bind_image(panel.image_session(), first)
        environment = first["factory_observations"]["environment"]
        data = dict(**frame, sn=panel.sn, report_id=first["report_id"], image=device.image_key(environment),
                    environment=environment, status="已测量", restored=True)
        panel.store.save_wifi(dict(data, code="SYS-014", gateway=dict(sent=5, received=5)))
        panel.store.save_wifi(dict(data, code="SYS-015", idle=dict(sent=100, received=100),
                                  up=dict(sent=25, received=24), down=dict(sent=25, received=23),
                                  recovery=dict(sent=100, received=100), status="有丢包"))
        work = panel.workbench
        work.show_environment()
        count = work.pass_count.text()
        assert work.case_items["SYS-014"].text(1) == "通过"
        assert work.case_items["SYS-015"].text(1) == "不通过"
        panel.mark_disconnected()
        panel.set_frame(dict(frame, stream_id="B"))
        panel._wifi_timer.stop()
        assert work.case_items["SYS-014"].text(1) == "有历史"
        panel.bind_image(panel.image_session(), dict(first, report_id="later"))
        assert work.case_items["SYS-014"].text(1) == "通过"
        assert "92.0%" in work.evidence_labels["SYS-015"].text()
        from rp1_monitor import ledger_sync
        ledger_sync.ensure(panel.store)
        ledger_sync.remember_cycle(panel.store, panel.sn, panel.sn + "#2", "OPEN", "2099-01-01T00:00:00Z")
        work.show_environment()
        assert work.case_items["SYS-014"].text(1) == "有历史"
        assert "上轮" in work.evidence_labels["SYS-015"].text()
        for new in (reading(), reading("2.0.4")):
            panel.bind_image(panel.image_session(), new)
            assert work.case_items["SYS-014"].text(1) == "镜像已变"
            assert "当前镜像未测" in work.evidence_labels["SYS-014"].text()
            assert panel.select_case("SYS-014")
        assert not work.wifi_buttons["SYS-014"].isEnabled()
        assert work.pass_count.text() == count
        panel.set_frame(dict(frame, robot_id="other"))
        assert "5/5" not in work.evidence_labels["SYS-014"].text()
        assert work.case_items["SYS-014"].text(1) != "通过"
        assert len(panel.store.wifi_history(panel.sn)) == 2
    finally:
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_no_reply_is_not_missing_and_report_uses_packet_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(device.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout="5 packets transmitted, 0 received, 100% packet loss"))
    empty = session.ping_result(device.command(["ping", "fixture"], optional=True), 5)
    assert empty == dict(sent=5, received=0)
    assert session.ping_result("5 packets transmitted, 5 received", 5) == dict(sent=5, received=5)
    monkeypatch.undo()
    environment = env()
    data = dict(code="SYS-014", sn="SYNTH", robot_id="fixture", source_kind="ros2",
                environment=environment, image=device.image_key(environment), restored=True)
    with closing(FactoryStore(tmp_path)) as store:
        store.save_wifi(dict(data, status="有丢包", gateway=empty))
        store.save_wifi(dict(data, status="已测量", gateway=dict(sent=5, received=5)))
        assert [row["verdict"] for row in store.wifi_history("SYNTH")] == ["通过", "不通过"]
        report = store.export_test_report("SYNTH", tmp_path).read_text()
        section = report.split("2.0.5 无线专项 · 实测记录")[1].split("</table>")[0]
        assert "通过" in section and "不通过" in section and "回包率 0.0%" in section
