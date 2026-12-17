"""All addresses, credentials, releases and readings here are synthetic, no wireless I/O."""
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


def test_native_entry_scan_select_password_and_hide_on_disconnect(tmp_path, monkeypatch):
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
        assert w.case_items["SYS-014"].isHidden()
        for v in ("2.0.3", "2.0.4", "2.0.6"):
            panel.bind_image(panel.image_session(), reading(v))
            assert not panel.select_case("SYS-015") and w.case_items["SYS-014"].isHidden()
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
        assert w.current_code == "SYS-001" and w.case_items["SYS-014"].isHidden()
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
