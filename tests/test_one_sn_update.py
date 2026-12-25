"""Use only temporary homes and a fake SSH peer."""

import hashlib
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_ledger_sync import CONTEXT, SN, Robot, entry, passing_board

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
    transport = SimpleNamespace(is_active=lambda: True)
    tunnel = SimpleNamespace(url="http://127.0.0.1:22222", transport=transport)
    conn = StationConnection(
        tunnel, identification, "tech@mock-robot", ("mock-robot", 22, 8891), relay_url=url
    )
    app.state.station.connections[robot] = conn
    client = TestClient(app, base_url="http://127.0.0.1:18980")
    auth = {
        "Authorization": "Bearer " + (tmp_path / "viewer-token.txt").read_text().strip(),
        "X-RP1-Station-Token": (tmp_path / "station-token.txt").read_text().strip(),
    }
    path = "/api/v1/station/observer-update"
    args = dict(robot_id=robot, sn=SN, version="0.4.1", relay_url=url)
    listing = dict(active_segment_id="recording", segments=[])

    def segments(c):
        c.robot_id, c.source_kind = robot, "ros2"
        return listing

    monkeypatch.setattr(FactoryClient, "list_segments", segments)
    probe = Mock(return_value=identification)
    monkeypatch.setattr(FactoryClient, "probe", probe)
    upload = Mock(return_value=dict(bundle_sha256=update.DIGEST, bundle_id="a" * 32))
    monkeypatch.setattr(CollectorManager, "_upload", upload)
    response = dict(
        robot_id=robot,
        sample_sn=SN,
        version=update.TARGET,
        running=True,
        bundle_sha256=update.DIGEST,
    )
    install = Mock(return_value=response)
    monkeypatch.setattr(CollectorManager, "request_over_ssh", install)
    assert (
        client.post(
            path, json=args, headers=dict(auth, Origin="http://127.0.0.1:18980")
        ).status_code
        == 403
    )
    assert client.post(path, json=args, headers=auth).json() == {"deferred": True}
    listing["active_segment_id"] = None
    with conn.deploy_lock:
        assert client.post(path, json=args, headers=auth).json() == {"deferred": True}
    assert not upload.called
    reply = client.post(path, json=args, headers=auth)
    assert reply.json().get("reconnected"), reply.text
    assert probe.called and install.call_args.args[1]["action"] == "auto-update"
    assert not conn.deploy_lock.locked() and not app.state.recorder.upgrading
    probe.return_value = dict(identification, robot_id="OTHER")
    assert client.post(path, json=args, headers=auth).status_code == 409


def test_idle_restart_rollback_and_identity_check(tmp_path, monkeypatch):
    peer = Robot(tmp_path / "h", monkeypatch)
    root = peer.home / runtime.MANAGED
    previous = runtime._json(root / "installation.json")
    previous.update(version="0.4.3")
    runtime._write(root / "installation.json", previous)
    request = dict(
        action="auto-update",
        robot_id="RP-1",
        expected_sn=SN,
        expected_version="0.4.3",
        target_version=update.TARGET,
        bundle_sha256=update.DIGEST,
    )
    monkeypatch.setattr(runtime, "_status", lambda root: dict(previous, running=True, pid=1))
    monkeypatch.setattr(runtime, "_owns_listener", lambda pid: True)
    monkeypatch.setattr(runtime, "_bundle", lambda *args: (None, {"version": update.TARGET}))
    stop = Mock()
    monkeypatch.setattr(runtime, "_stop", stop)
    idle = Mock(side_effect=ValueError("busy"))
    monkeypatch.setattr(runtime, "_inactive", idle)
    with pytest.raises(ValueError, match="busy"):
        runtime.main(request, _home=peer.home)
    idle.side_effect = None
    with pytest.raises(ValueError, match="变化"):
        runtime.main(dict(request, expected_sn="wrong"), _home=peer.home)
    assert not stop.called

    def broken(*args, **kwargs):
        runtime._write(root / "installation.json", dict(previous, version="broken"))
        raise ValueError("install failed")

    monkeypatch.setattr(runtime, "_install", broken)
    start = Mock()
    monkeypatch.setattr(runtime, "_start", start)
    monkeypatch.setattr(runtime, "_process", lambda _: None)
    with pytest.raises(ValueError, match="恢复原版本"):
        runtime.main(request, _home=peer.home)
    stop.assert_called_once_with(root, graceful_only=True)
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

    from rp1_monitor.desktop_ledger import SerialReviewDialog
    from rp1_monitor.desktop_robot_results import RobotResultsPanel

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
    panel = RobotResultsPanel(host)
    host.factory_panel = SimpleNamespace(
        busy=False,
        board_queue=[],
        result_summary=SimpleNamespace(busy=False),
        _motion_worker=None,
        _motion_active_id="live",
    )
    host.joint_inspection_panel = SimpleNamespace()
    host.platform_worker = None
    panel.observer_pending = ("0.4.1", SN)
    request = Mock(return_value=dict(version=update.TARGET, reconnected=True))
    monkeypatch.setattr(update, "request", request)
    assert not panel._update_observer(("RP-1",), CONTEXT)
    assert not request.called
    host.factory_panel._motion_active_id = None
    assert panel._update_observer(("RP-1",), CONTEXT)
    assert not host.isEnabled()
    deadline = time.monotonic() + 5
    while panel.worker and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert host.isEnabled() and "验证重连" in panel.observer_note
    request.assert_called_once()
    host.close()
