"""Use only temporary homes and a fake SSH peer."""

import hashlib
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_ledger_sync import CONTEXT, SN, Robot, entry, passing_board

from rp1_monitor import collector_maintenance as maintenance
from rp1_monitor import collector_runtime as runtime
from rp1_monitor import observer_update as update
from rp1_monitor import sn_correction as serial
from rp1_monitor.collector_manager import CollectorManager, default_bundle_path
from rp1_monitor.factory_client import FactoryClient
from rp1_monitor.station import StationConnection, create_station_app


def test_bundled_observer_is_pinned_and_never_downgraded():
    path = default_bundle_path()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == update.DIGEST
    with zipfile.ZipFile(path) as archive:
        assert json.loads(archive.read("manifest.json"))["version"] == update.TARGET
    assert update.outdated("0.4.6+20261220.12")
    assert not update.outdated(update.TARGET)
    assert not update.outdated("0.4.7")
    with pytest.raises(ValueError):
        update.outdated("unknown")


def test_automatic_install_requires_idle_and_fresh_reconnect(tmp_path, monkeypatch):
    app = create_station_app(tmp_path)
    url = "http://127.0.0.1:12345"
    robot = "RP-1"
    identification = dict(robot_id=robot, source_kind="ros2")
    key = SimpleNamespace(asbytes=lambda: b"test host")
    transport = SimpleNamespace(
        is_active=lambda: True, get_remote_server_key=lambda: key, is_authenticated=lambda: True
    )
    tunnel = SimpleNamespace(url="http://127.0.0.1:22222", transport=transport)
    conn = StationConnection(
        tunnel, identification, "tech@mock-robot", ("mock-robot", 22, 8891), relay_url=url
    )
    conn.maintenance = dict(plan="update", machine="a", robot_id=robot, sn=SN, version="0.4.1")
    conn.host_pin = update.fingerprint(key)
    conn.scoped_host = True
    app.state.station.connections[robot] = conn
    client = TestClient(app, base_url="http://127.0.0.1:18980")
    auth = {
        "Authorization": "Bearer " + (tmp_path / "viewer-token.txt").read_text().strip(),
        "X-RP1-Station-Token": (tmp_path / "station-token.txt").read_text().strip(),
    }
    path = "/api/v1/station/observer-maintenance"
    args = dict(robot_id=robot, relay_url=url, approve="update")
    previous = conn.maintenance
    current = dict(
        previous,
        plan="healthy",
        version=update.TARGET,
        process={"pid": 8},
        healthy=True,
        bundle_sha256=update.DIGEST,
    )
    diagnosis = Mock(return_value=previous)
    monkeypatch.setattr(update, "probe", diagnosis)
    probe = Mock(return_value=identification)
    monkeypatch.setattr(FactoryClient, "probe", probe)
    upload = Mock(return_value=dict(bundle_sha256=update.DIGEST, bundle_id="a" * 32))
    monkeypatch.setattr(CollectorManager, "_upload", upload)

    def answer(*args):
        diagnosis.return_value = current
        return dict(current, completed="update")

    install = Mock(side_effect=answer)
    monkeypatch.setattr(CollectorManager, "request_over_ssh", install)
    assert (
        client.post(
            path, json=args, headers=dict(auth, Origin="http://127.0.0.1:18980")
        ).status_code
        == 403
    )
    fleet = app.state.recorder
    fleet.upgrading.add(robot)
    assert client.post(path, json=args, headers=auth).status_code == 409
    fleet.upgrading.clear()
    with conn.deploy_lock:
        assert client.post(path, json=args, headers=auth).json()["plan"] == "defer"
    assert not upload.called
    reply = client.post(path, json=args, headers=auth)
    assert reply.json().get("completed") == "update", reply.text
    assert probe.called and install.call_args.args[1]["action"] == "maintenance-apply"
    assert not conn.deploy_lock.locked() and not fleet.upgrading
    assert client.post(path, json=args, headers=auth).json()["plan"] == "healthy"
    assert install.call_count == upload.call_count == 1
    diagnosis.return_value = previous
    conn.maintenance = previous
    probe.return_value = dict(identification, robot_id="OTHER")
    assert client.post(path, json=args, headers=auth).status_code == 409
    assert not fleet.upgrading and not conn.deploy_lock.locked()


def test_idle_restart_rollback_and_identity_check(tmp_path, monkeypatch):
    peer = Robot(tmp_path / "h", monkeypatch)
    root = peer.home / runtime.MANAGED
    previous = runtime._json(root / "installation.json")
    previous.update(version="0.4.3")
    runtime._write(root / "installation.json", previous)
    before = dict(
        plan="update",
        robot_id="RP-1",
        sn=SN,
        version="0.4.3",
        process={"pid": 101},
        healthy=True,
        machine="a",
    )
    request = dict(
        action="maintenance-apply",
        robot_id="RP-1",
        before=before,
        release=dict(version=update.TARGET, digest=update.DIGEST),
        bundle_sha256=update.DIGEST,
    )
    monkeypatch.setattr(runtime, "_upload_directory", lambda *args: True)
    monkeypatch.setattr(runtime, "_owns_listener", lambda pid: True)
    monkeypatch.setattr(runtime, "_bundle", lambda *args: (None, {"version": update.TARGET}))
    stop = Mock()
    monkeypatch.setattr(runtime, "_stop", stop)
    inspect = Mock(return_value=dict(before, plan="defer"))
    monkeypatch.setattr(maintenance, "inspect", inspect)
    monkeypatch.setattr(maintenance, "live_idle", Mock())
    with pytest.raises(ValueError, match="改变"):
        runtime.main(request, _home=peer.home)
    inspect.return_value = dict(before, sn="wrong")
    with pytest.raises(ValueError, match="改变"):
        runtime.main(request, _home=peer.home)
    inspect.return_value = before
    assert not stop.called

    def broken(*args, **kwargs):
        runtime._write(root / "installation.json", dict(previous, version="broken"))
        raise ValueError("install failed")

    monkeypatch.setattr(runtime, "_install", broken)
    start = Mock()
    monkeypatch.setattr(runtime, "_start", start)
    monkeypatch.setattr(runtime, "_process", Mock(side_effect=[before["process"], None]))
    monkeypatch.setattr(runtime, "_port_open", lambda: False)
    with pytest.raises(ValueError, match="恢复旧安装指针"):
        runtime.main(request, _home=peer.home)
    stop.assert_called_once_with(root, check_active=False, graceful_only=True)
    assert runtime._json(root / "installation.json") == previous
    start.assert_called_once_with(root, automatic=True)


def test_serial_proof_expires_on_intervening_measurement(tmp_path, monkeypatch):
    peer = Robot(tmp_path / "unit", monkeypatch)

    def call(**args):
        return peer.exchange(CONTEXT, args)

    header = call(op="bind", sn=SN, expected_archive_id=None)["header"]
    args = dict(
        source_sn=SN,
        sn="OFFICIAL",
        expected_archive_id=header["archive_id"],
        expected_os_instance_id="os-a",
        expected_hw_fingerprint="hw-1",
    )
    proof = call(op="review_sn", **args)["proof"]
    event = serial.ledger.from_v1(entry("SYS-002", "a", "通过"), SN + "#1")
    call(op="append", sn=SN, expected_archive_id=header["archive_id"], events=[event])
    with pytest.raises(ValueError, match="变化"):
        call(op="correct_sn", proof=proof, **args)
    assert call(op="read")["header"]["sn"] == SN


def test_board_and_void_keep_original_time_and_parents():
    raw = [serial.ledger.from_v1(row, SN + "#1") for row in passing_board()]
    raw.append(
        serial.core.make_event(
            sn=SN,
            cycle_id=SN + "#1",
            kind="void",
            operator="A",
            verdict=None,
            row_key=raw[0]["row_key"],
            parents=[raw[0]["event_id"]],
            hlc=[10, 0, "PC"],
            origin="PC",
        )
    )
    revised = serial.project_originals(raw, SN, "OFFICIAL", "RP-1", "28轴")
    for e, r in zip(raw, revised):
        assert e["event_id"] == r["summary"]["sn_source"]["event_id"]
        assert e["evidence"] == r["evidence"] and serial.core.actual_time(
            e
        ) == serial.core.actual_time(r)
    assert revised[-1]["parents"] == [revised[0]["event_id"]]
    with pytest.raises(ValueError):
        serial.project_originals(raw, SN, "OFFICIAL", "RP-2", "28轴")


def test_review_requires_full_plate_and_idle_update_waits_for_test(monkeypatch, tmp_path):
    import time

    from PySide6.QtWidgets import QApplication, QWidget

    from rp1_monitor import desktop_maintenance as driver
    from rp1_monitor.desktop_ledger import SerialReviewDialog

    app = QApplication.instance() or QApplication([])
    dialog = SerialReviewDialog(
        dict(
            robot="RP-1",
            primary="S-1205",
            source="S-1221",
            count=10,
            local=2,
            device=3,
            wireless=1,
            token="a" * 64,
        )
    )
    dialog.nameplate.setText("S-1221")
    dialog.confirm.setChecked(True)
    dialog.reason.setText("核对铭牌")
    assert not dialog.proceed.isEnabled()
    dialog.nameplate.setText("S-1205")
    assert dialog.proceed.isEnabled() and dialog.confirmation()["mode"] == "sn_correction"
    values = dict(dialog.check, os_changed=True, header_changed=True)
    dialog.close()
    for hw_changed in (True, False):
        dialog = SerialReviewDialog(dict(values, hw_changed=hw_changed))
        dialog.nameplate.setText(values["primary"])
        dialog.reason.setText("已核对铭牌和系统")
        dialog.confirm.setChecked(True)
        if hw_changed:
            assert not dialog.proceed.isEnabled()
            dialog.change.setCurrentIndex(1)
        assert dialog.proceed.isEnabled() and dialog.confirmation()["archive_checked"]
        assert dialog.confirmation()["identity_change"] == (
            "fingerprint_changed" if hw_changed else "os_reimaged"
        )
        dialog.close()
    monkeypatch.setattr("rp1_monitor.workbench_activity.PROCFS", tmp_path)
    monkeypatch.setattr("rp1_monitor.update_preflight.pending_desktop_workers", lambda: [])
    host = QWidget()
    panel = driver.MaintenanceDriver(host)
    host.factory_panel = SimpleNamespace(
        busy=False,
        board_queue=[],
        result_summary=SimpleNamespace(busy=False),
        _motion_worker=None,
        _motion_active_id="live",
    )
    host.joint_inspection_panel = SimpleNamespace()
    host.platform_worker = None
    from PySide6.QtWidgets import QComboBox, QLabel

    host.connection_label = QLabel()
    host.maintenance_status = QLabel()
    host.station_robots = QComboBox()
    host.station_url = "http://127.0.0.1:18980"
    host.station_token_file = "fixture"
    host._closing = False
    host.test_robot = None
    url = "http://127.0.0.1:12345"
    host.station_connections = {"RP-1": dict(maintenance=dict(plan="update"), relay_url=url)}
    request = Mock(return_value=dict(plan="healthy", version=update.TARGET, completed="update"))
    monkeypatch.setattr(driver, "request", request)
    panel.tick()
    assert not request.called
    host.factory_panel._motion_active_id = None
    panel.due.clear()
    panel.tick()
    assert not host.isEnabled()
    deadline = time.monotonic() + 5
    while panel.worker and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert host.isEnabled() and "已核对新进程" in host.maintenance_status.text()
    request.assert_called_once()
    host.close()
