"""Collector sample identity in temporary installations; no SSH or robot hardware."""

import hashlib
import json
import platform
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

from rp1_monitor import collector_runtime as runtime
from rp1_monitor.collector_manager import CollectorManager

ROBOT = "RP1-SYNTHETIC"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.os, "geteuid", lambda: 1000)
    return tmp_path


def run(home, action, **fields):
    return runtime.main({"action": action, "robot_id": ROBOT, **fields}, _home=home)


def legacy_install(home):
    path = home / ".local/share/rp1-monitor/legacy"
    module = path / ".venv/lib/rp1_robot/__init__.py"
    module.parent.mkdir(parents=True)
    module.touch()
    ros = home / "ros-setup.bash"
    ros.touch()
    runtime._write(path / "installation.json", {
        "robot_id": ROBOT, "standalone_dependencies": True,
        "verified": {"package": "0.4.0", "module": str(module)},
        "dependency_directory": str(path / ".venv"),
    })
    runtime._write(path / "observer-config.json", {"robot_id": ROBOT, "ros_setup": str(ros)})
    runtime._write(path / "profile.json", {"robot_id": ROBOT})
    return path


def offline_bundle(home):
    path = home / runtime.UPLOAD / (uuid.uuid4().hex + ".zip")
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = {"wheelhouse/rp1_monitor_robot-0.4.0-py3-none-any.whl": b"test wheel",
               "wheelhouse/pip-1-py3-none-any.whl": b"test bootstrap",
               "scripts/start-robot.sh": b"exit 0", "scripts/observer-fastdds-profile.xml": b"<test/>"}
    manifest = {"schema": 1, "package": runtime.PRODUCT, "version": "0.4.0",
                "python": list(sys.version_info[:2]), "machine": platform.machine(),
                "files": {key: hashlib.sha256(data).hexdigest() for key, data in entries.items()}}
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        archive.writestr("manifest.json", json.dumps(manifest))
    return {"bundle_id": path.stem, "bundle_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def test_install_read_change_and_update_keep_binding_and_history(home, monkeypatch):
    # Exercise bundle validation, configuration copying and the committed installation
    # pointer; only the target architecture's venv, pip and ROS checks are synthetic.
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: str(path) == "/opt/ros/jazzy/setup.bash" or is_file(path))
    monkeypatch.setattr(runtime.venv.EnvBuilder, "create", lambda self, target: target.mkdir())

    def fake_python(command, **kwargs):
        if command[-2].endswith("/.venv"):
            runtime._write(Path(command[-2]).parent / "profile.json", {"robot_id": ROBOT})

    monkeypatch.setattr(runtime.subprocess, "run", fake_python)
    with pytest.raises(ValueError, match="SN"):
        run(home, "install", **offline_bundle(home))
    root = home / runtime.MANAGED
    assert not root.exists()
    assert run(home, "install", sample_sn=" S-001 ", **offline_bundle(home))["sample_sn"] == "S-001"
    assert runtime.main({"action": "status"}, _home=home)["sample_sn"] == "S-001"
    history = root / "state/original.json"
    history.write_bytes(b'{"sn":"S-001","history":"immutable"}')
    first = runtime._json(root / "installation.json")
    assert run(home, "set_sample_sn", sample_sn="S-002", expected_sample_sn="S-001")["sample_sn"] == "S-002"
    assert runtime._json(root / "installation.json") == {**first, "sample_sn": "S-002"}
    for fields in ({}, {"expected_sample_sn": "S-001"}, {"robot_id": "OTHER", "expected_sample_sn": "S-002"}):
        with pytest.raises(ValueError):
            run(home, "set_sample_sn", sample_sn="S-003", **fields)
    with pytest.raises(ValueError, match="单独"):
        run(home, "update", sample_sn="S-003", **offline_bundle(home))
    assert run(home, "update", **offline_bundle(home))["sample_sn"] == "S-002"
    assert runtime._sample_identity(home, root, ROBOT) == "S-002"
    assert runtime._current(root)[0]["release"] != first["release"]
    assert history.read_bytes() == b'{"sn":"S-001","history":"immutable"}'

    # An old managed pointer can update before the operator registers the sample.
    old = runtime._json(root / "installation.json")
    old.pop("sample_sn")
    runtime._write(root / "installation.json", old)
    assert run(home, "update", **offline_bundle(home))["sample_sn"] is None
    assert run(home, "set_sample_sn", sample_sn="S-004", expected_sample_sn=None)["sample_sn"] == "S-004"


def test_verified_legacy_accepts_first_binding_without_reinstall(home):
    root = home / runtime.MANAGED
    assert runtime._sample_identity(home, root, ROBOT) is None
    path = legacy_install(home)
    original = runtime._json(path / "installation.json")
    assert runtime.main({"action": "status"}, _home=home)["sample_sn"] is None
    with pytest.raises(ValueError, match="上次读取"):
        run(home, "set_sample_sn", sample_sn="S-001")
    run(home, "set_sample_sn", sample_sn="S-001", expected_sample_sn=None)
    assert runtime._sample_identity(home, root, ROBOT) == "S-001"
    assert runtime.main({"action": "status"}, _home=home)["sample_sn"] == "S-001"
    assert runtime._json(path / "installation.json") == {**original, "sample_sn": "S-001"}
    with pytest.raises(ValueError, match="原采集端"):
        run(home, "install", sample_sn="different", **offline_bundle(home))
    assert not root.exists()


def test_pc_does_not_send_sample_edit_as_software_update(home, monkeypatch):
    manager = CollectorManager("test@synthetic", "test-password", home / "known_hosts")
    monkeypatch.setattr(manager, "_connect", lambda: None)
    monkeypatch.setattr(manager, "request_over_ssh", lambda transport, request: request)
    monkeypatch.setattr(manager, "_upload", lambda *args: {})
    bundle = home / "bundle.zip"
    bundle.touch()
    assert manager.run("update", bundle, robot_id=ROBOT) == {"action": "update", "robot_id": ROBOT}
    with pytest.raises(ValueError, match="单独"):
        manager.run("update", bundle, robot_id=ROBOT, sample_sn="S-IMPLICIT")
    with pytest.raises(ValueError, match="刷新"):
        manager.run("set_sample_sn", robot_id=ROBOT, sample_sn="S-001")
    fields = manager.run("set_sample_sn", robot_id=ROBOT, sample_sn="S-001", expected_sample_sn=None)
    assert fields["sample_sn"] == "S-001" and fields["expected_sample_sn"] is None


def test_desktop_refresh_and_explicit_change(home, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from rp1_monitor.desktop_collector import CollectorDialog

    app = QApplication.instance() or QApplication([])
    widget = CollectorDialog({"target": "test@synthetic", "known_hosts": home / "known_hosts"})
    calls = []
    monkeypatch.setattr(CollectorManager, "_connect", lambda _: None)

    def request(transport, fields):
        calls.append(fields)
        return runtime.main(fields, _home=home)

    monkeypatch.setattr(CollectorManager, "request_over_ssh", staticmethod(request))
    legacy_install(home)
    widget.password.setText("test-password")
    try:
        widget.request("status")
        assert widget.worker.wait(5000)
        app.processEvents()
        assert widget.robot_id.text() == ROBOT and widget.sample_sn.text() == ""
        assert "未登记" in widget.status.text()
        widget.sample_sn.setText("SN-001")
        prompts = []

        def cancel(box):
            prompts.append(box.text())
            return QMessageBox.StandardButton.Cancel

        monkeypatch.setattr(QMessageBox, "exec", cancel)
        widget.save_sn_button.click()
        assert len(calls) == 1 and "未登记" in prompts[0] and "SN-001" in prompts[0]
        monkeypatch.setattr(QMessageBox, "exec", lambda box: QMessageBox.StandardButton.Yes)
        widget.save_sn_button.click()
        assert widget.worker.wait(5000)
        app.processEvents()
        assert calls[-1] == {"action": "set_sample_sn", "robot_id": ROBOT,
                             "expected_sample_sn": None, "sample_sn": "SN-001"}
        assert widget.snapshot["sample_sn"] == "SN-001"
        widget.target.setText("test@another-synthetic")
        assert widget.sample_sn.text() == "" and widget.snapshot is None
    finally:
        widget.close()
