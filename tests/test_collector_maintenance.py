"""Exercise the native control API, SSH payload and actual release bytes. No hardware."""

import io
import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import paramiko
import pytest

from rp1_monitor import collector_maintenance as cm
from rp1_monitor import collector_runtime as rt
from rp1_monitor import observer_update as update
from rp1_monitor import station
from rp1_monitor.collector_manager import RUNTIME_HELPERS, _runtime_command, default_bundle_path
from rp1_monitor.collector_release import DIGEST, bundled, verify
from rp1_monitor.ssh_transport import fingerprint

ROBOT = "RP-1"
SN = "sample"
FRAME = dict(
    robot_id=ROBOT,
    source_kind="ros2",
    upload={"stage": "robot_buffer"},
    stream_id="a",
    sampled_at="2026-12-25",
    catalog=[],
    values={},
    ages_ms={},
    topic_ages_ms={},
)
LIVE = {"pid": 101, "start_time": "50"}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "_fingerprints", lambda: ("os", "hw"))
    monkeypatch.setattr(rt, "_legacy_running", lambda path: False)
    monkeypatch.setattr(rt, "_port_open", lambda: False)
    monkeypatch.setattr(rt, "_owns_listener", lambda pid: pid == LIVE["pid"])
    monkeypatch.setattr(cm, "environment", lambda *args: None)
    monkeypatch.setattr(rt, "_check_launch", lambda: None)
    monkeypatch.setattr(rt.os, "sched_getaffinity", lambda pid: {1, 2, 3, 7} if pid == LIVE["pid"] else {1, 2, 3})
    return tmp_path


def report(home, **more):
    return rt.main(dict(action="maintenance-probe", release=bundled(), **more), _home=home)


def managed(home, version=update.TARGET):
    root = home / rt.MANAGED
    release = root / "releases" / ("a" * 32)
    site = release / ".venv/lib/python3.12/site-packages"
    site.mkdir(parents=True)
    (release / ".venv/bin").mkdir()
    shutil.copy(sys.executable, release / ".venv/bin/python")
    (release / ".venv/pyvenv.cfg").write_text("include-system-site-packages = true\n")
    rt._write(root / rt.MARKER, dict(schema=1, product=rt.PRODUCT, robot_id=ROBOT))
    rt._write(
        root / "installation.json",
        dict(
            release=release.name,
            version=version,
            robot_id=ROBOT,
            sample_sn=SN,
            bundle_sha256=DIGEST,
        ),
    )
    rt._write(release / "profile.json", {"robot_id": ROBOT})
    rt._write(
        release / "observer-config.json",
        {"robot_id": ROBOT, "ros_setup": "/opt/ros/jazzy/setup.bash"},
    )
    (root / "state").mkdir()
    (release / "state").symlink_to(root / "state")
    with zipfile.ZipFile(default_bundle_path()) as package:
        package.extractall(release)
        for name in package.namelist():
            if name.endswith(".whl") and not name.startswith("wheelhouse/pip-"):
                with zipfile.ZipFile(io.BytesIO(package.read(name))) as wheel:
                    wheel.extractall(site)
    shutil.copy(release / "scripts/start-robot.sh", release / "start-observer.sh")
    shutil.copy(
        release / "scripts/observer-fastdds-profile.xml", release / "observer-fastdds-profile.xml"
    )
    return root, release, site


def running(monkeypatch):
    monkeypatch.setattr(cm, "owned_process", lambda *args: None)
    monkeypatch.setattr(rt, "_process", lambda root: LIVE)
    monkeypatch.setattr(rt, "_port_open", lambda: True)
    values = {
        "/api/v1/doctor": {"snapshot": FRAME},
        "/api/v1/state": FRAME,
        "/api/v1/factory/segments": dict(active_segment_id=None, segments=[], fault=""),
        "/api/v1/mtbf/runs": dict(active_segment_id=None, segments=[], fault=""),
        "/api/v1/board-diagnostics": dict(FRAME, job=None),
    }
    monkeypatch.setattr(rt, "_api", values.__getitem__)
    return values


def test_ssh_command_is_small_readonly_and_self_contained(tmp_path):
    for action in ("maintenance-probe", "maintenance-apply"):
        command = _runtime_command(helpers=RUNTIME_HELPERS[action])
        assert len(command) < 100000
        result = subprocess.run(
            shlex.split(command),
            input=json.dumps({"action": action}),
            cwd=tmp_path,
            env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        )
        data = json.loads(result.stdout)
        assert data.get("plan") == "enroll" or data.get("ok") is False and "error" in data
        assert not list(tmp_path.iterdir())


def test_unauthorized_new_device_never_writes(machine):
    initial = report(machine)
    assert initial["plan"] == "enroll" and not list(machine.iterdir())
    binding = dict(robot_id=ROBOT, sn=SN, machine="another")
    assert report(machine, enrollment=binding)["plan"] == "enroll"
    binding["machine"] = initial["machine"]
    assert report(machine, enrollment=binding)["plan"] == "install"
    assert not list(machine.iterdir())
    with pytest.raises(ValueError, match="变化"):
        report(machine, enrollment=binding, robot_id="OTHER")
    assert not list(machine.iterdir())


def test_trusted_bundle_and_dependencies_cannot_be_replaced(tmp_path):
    path = tmp_path / "other.zip"
    path.write_bytes(default_bundle_path().read_bytes() + b"modified")
    with pytest.raises(ValueError, match="发行摘要"):
        verify(path)
    assert len(bundled()["site"]) >= 600


def test_running_collector_is_checked_on_its_own_pid_not_ssh(machine, monkeypatch):
    root, _, _ = managed(machine)
    running(monkeypatch)
    monkeypatch.setattr(rt, "_check_launch", lambda: pytest.fail("unexpected launch probe"))
    assert rt.os.sched_getaffinity(0) == {1, 2, 3}
    status = report(machine)
    assert status["plan"] == "healthy"
    assert "采集进程允许 CPU 1,2,3,7" in update.projection(status)["reason"]
    assert rt._status(root)["cpu_affinity"] == [1, 2, 3, 7]
    monkeypatch.setattr(rt.os, "sched_getaffinity", lambda pid: {1, 2, 3})
    status = report(machine)
    assert status["plan"] == "defer" and status["healthy"]
    assert "实测 1,2,3，要求 1,2,3,7" in status["reason"]
    assert rt._status(root)["cpu_affinity"] == [1, 2, 3]
    monkeypatch.setattr(rt.os, "sched_getaffinity", Mock(side_effect=ProcessLookupError()))
    assert rt._status(root)["cpu_affinity"] is None
    assert "未取得" in report(machine)["reason"]


def test_launch_check_before_maintenance_does_not_stop_live_collector(machine, monkeypatch):
    managed(machine)
    running(monkeypatch)["/api/v1/doctor"] = {}
    monkeypatch.setattr(rt, "_check_launch", Mock(side_effect=ValueError("缺少启动工具 taskset")))
    monkeypatch.setattr(rt, "_stop", lambda *a, **kw: pytest.fail("unexpected stop"))
    status = report(machine)
    assert status["plan"] == "defer" and "缺少启动工具 taskset" in status["reason"]


def test_new_ssh_mask_probe_shows_real_collector_status_and_release(machine, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.desktop_collector import CollectorDialog

    app = QApplication.instance() or QApplication([])
    root, _, _ = managed(machine)
    running(monkeypatch)
    dialog = CollectorDialog({"target": "test@synthetic", "known_hosts": machine / "known_hosts"})
    try:
        result = rt._status(root)
        dialog.completed(result)
        status = dialog.status.text()
        assert update.TARGET in status and "版本和摘要一致" in status and "允许 CPU 1,2,3,7" in status
        dialog.completed(dict(result, cpu_affinity=[2, 3], bundle_sha256="0" * 64))
        status = dialog.status.text()
        assert "请核对版本及摘要" in status and "允许 CPU 2,3" in status and "1,2,3,7" not in status
        dialog.completed(dict(result, cpu_affinity=None))
        assert "CPU 未读到" in dialog.status.text()
    finally:
        dialog.close()
        app.processEvents()


def test_launch_probe_checks_tools_then_child_affinity(monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda c: None if c == "flock" else "/usr/bin/" + c)
    run = Mock()
    monkeypatch.setattr(rt.subprocess, "run", run)
    with pytest.raises(ValueError, match="缺少采集端启动工具 flock"):
        rt._check_launch()
    run.assert_not_called()
    monkeypatch.setattr(rt.shutil, "which", lambda c: "/usr/bin/" + c)
    run.return_value = SimpleNamespace(returncode=0, stdout=b"1,2,3,7\n")
    rt._check_launch()
    assert run.call_args.args[0][:4] == ["/usr/bin/taskset", "--cpu-list", "1,2,3,7", sys.executable]
    run.return_value = SimpleNamespace(returncode=0, stdout=b"1,2,3\n")
    with pytest.raises(ValueError, match="实测 1,2,3"):
        rt._check_launch()
    run.return_value = SimpleNamespace(returncode=1, stdout=b"")
    with pytest.raises(ValueError, match="实测 未取得"):
        rt._check_launch()
    run.side_effect = PermissionError()
    with pytest.raises(ValueError, match="无法完成采集端 CPU 启动预检"):
        rt._check_launch()


def test_health_integrity_and_rollback_floor(machine, monkeypatch):
    root, release, site = managed(machine)
    assert report(machine)["plan"] == "start"
    values = running(monkeypatch)
    assert report(machine)["plan"] == "healthy"
    (root / "observer.log").write_text("activity")
    (root / "state/new-data").write_bytes(b"new evidence")
    rt._write(release / "observer-config.json", dict(robot_id=ROBOT, ros_domain_id="33"))
    assert report(machine)["plan"] == "healthy"
    for path in (
        site / "rp1_robot/agent.py",
        site / "httpx/__init__.py",
        release / "start-observer.sh",
        release / "scripts/calibration_runtime.py",
        release / "scripts/update_deploy.sh",
        release / "manifest.json",
        release / ".venv/bin/python",
    ):
        original = path.read_bytes()
        path.write_bytes(b"bad")
        assert report(machine)["plan"] == "repair", path
        path.write_bytes(original)
    values["/api/v1/doctor"] = {}
    assert report(machine)["plan"] == "restart"
    (site / "rp1_robot/__init__.py").write_text('__version__ = "0.5.0"')
    assert report(machine)["plan"] == "newer"
    (site / "rp1_robot/__init__.py").unlink()
    info = rt._json(root / "installation.json")
    rt._write(root / "installation.json", dict(info, version="0.5.1"))
    assert report(machine)["plan"] == "newer"


def test_race_and_test_blockers(machine, monkeypatch):
    root, _, _ = managed(machine, "0.4.1")
    values = running(monkeypatch)
    first = report(machine)
    assert first["plan"] == "update"
    for key in ("/api/v1/factory/segments", "/api/v1/mtbf/runs"):
        original = values[key]
        for changed in (
            {},
            dict(original, active_segment_id="run"),
            dict(original, offline_task={"running": True}),
            dict(original, fault="damaged"),
            dict(original, segments=[dict(FRAME, state="recording")]),
        ):
            values[key] = changed
            assert report(machine)["plan"] == "defer"
        values[key] = original
    values["/api/v1/board-diagnostics"]["job"] = {"state": "running"}
    assert report(machine)["plan"] == "defer"
    values["/api/v1/board-diagnostics"]["job"] = None
    pending = root / "state/mtbf-segments/offline-task.json"
    pending.parent.mkdir()
    pending.write_text("{}")
    stop = Mock()
    monkeypatch.setattr(rt, "_stop", stop)
    with pytest.raises(ValueError, match="改变"):
        rt.main(
            dict(action="maintenance-apply", release=bundled(), robot_id=ROBOT, before=first),
            _home=machine,
        )
    assert not stop.called and not (root.parent / ".rp1-collector-managed.lock").exists()
    pending.unlink()
    values["/api/v1/state"] = dict(FRAME, robot_id="WRONG")
    assert report(machine)["plan"] == "defer"
    monkeypatch.setattr(rt, "_owns_listener", lambda pid: False)
    with pytest.raises(ValueError, match="端口"):
        report(machine)


def test_offline_sqlite_idle_proof(machine):
    root, _, _ = managed(machine)
    folder = root / "state/factory-segments" / ("a" * 36)
    folder.mkdir(parents=True)
    con = sqlite3.connect(folder / "segment.sqlite")
    with con:
        con.execute("CREATE TABLE metadata(key TEXT, value TEXT)")
        con.execute(
            "INSERT INTO metadata VALUES('segment',?)",
            [json.dumps(dict(FRAME, state="recording", segment_id=folder.name))],
        )
    assert report(machine)["plan"] == "defer"
    with con:
        con.execute(
            "UPDATE metadata SET value=?",
            [json.dumps(dict(FRAME, state="sealed", segment_id=folder.name))],
        )
    con.close()
    assert report(machine)["plan"] == "start"


def test_stopped_start_without_package_or_kill(machine, monkeypatch):
    root, _, _ = managed(machine)
    before = report(machine)
    monkeypatch.setattr(rt, "_start", lambda *args, **kwargs: running(monkeypatch))
    monkeypatch.setattr(rt, "_stop", Mock(side_effect=AssertionError))
    monkeypatch.setattr(rt, "_install", Mock(side_effect=AssertionError))
    after = rt.main(
        dict(action="maintenance-apply", robot_id=ROBOT, release=bundled(), before=before),
        _home=machine,
    )
    assert after["completed"] == "start" and after["healthy"]
    assert rt._owned(root)["robot_id"] == ROBOT


def test_station_can_connect_before_doctor_and_recover(tmp_path, monkeypatch):
    app = station.create_station_app(tmp_path)
    manager = app.state.station
    monkeypatch.setattr(manager.store.engine.dialect, "name", "postgresql")
    monkeypatch.setattr(manager.store, "configure", Mock())
    key = paramiko.ECDSAKey.generate()
    live = [True]

    def tunnel(*args, **kwargs):
        keys = paramiko.HostKeys()
        keys.add("mock", key.get_name(), key)
        keys.save(str(args[2]))
        transport = SimpleNamespace(
            is_active=lambda: live[0],
            is_authenticated=lambda: True,
            get_remote_server_key=lambda: key,
        )
        return SimpleNamespace(transport=transport, close=Mock(), url="http://127.0.0.1:2222")

    manager.tunnel_factory = Mock(side_effect=tunnel)
    current = dict(
        robot_id=ROBOT, version=update.TARGET, machine="a", sn=SN, plan="start", healthy=False
    )
    diagnosis = Mock(return_value=current)
    monkeypatch.setattr(update, "probe", diagnosis)

    def read(client, method, url):
        assert ":2222" not in url, "stopped collector must not require a preview"
        raise KeyError()

    monkeypatch.setattr(station, "read_json", read)
    monkeypatch.setattr(
        manager,
        "_start_relay",
        lambda conn, device: setattr(conn, "relay_url", "http://127.0.0.1:3001"),
    )
    query = station.ConnectRequest(target="robo@mock", password="fixture", auto_reconnect=True)
    status = manager.connect(query)
    assert status["connected"] and status["maintenance"]["plan"] == "start"
    assert "fixture" not in json.dumps(status)
    conn = manager.connections[ROBOT]
    assert conn.host_pin == fingerprint(key)
    initial = conn.tunnel.transport
    live[0] = False
    follow = station.ObserverUpdateRequest(robot_id=ROBOT, relay_url=conn.relay_url)
    diagnosis.return_value = dict(current, machine="b")
    with pytest.raises(ValueError, match="变化"):
        update.install(manager, follow)
    assert conn.tunnel.transport is initial
    diagnosis.return_value = current
    assert update.install(manager, follow)["plan"] == "start"
    assert conn.tunnel.transport is not initial
    assert manager.tunnel_factory.call_args.kwargs["required_key"] == fingerprint(key)
    manager.disconnect()
    assert conn.reconnect_password is None


@pytest.mark.parametrize("first", (True, False))
def test_real_bundle_install_and_same_version_repair_machine_simulated(machine, monkeypatch, first):
    # Use the actual installer, root ownership, bundle validation, release switching
    # and validators. Only CPU/ROS, execution of ARM binaries and process I/O are faked.
    root = machine / rt.MANAGED
    if not first:
        root, release, site = managed(machine)
        (site / "rp1_robot/agent.py").write_bytes(b"damaged")
        (root / "state/untouched").write_text("evidence")
        (release / "observer-config.json").write_text(
            json.dumps(
                dict(robot_id=ROBOT, ros_setup="/opt/ros/jazzy/setup.bash", ros_domain_id="77")
            )
        )
    enrollment = dict(sn=SN, robot_id=ROBOT, machine=report(machine)["machine"]) if first else None
    before = report(machine, enrollment=enrollment)
    assert before["plan"] == ("install" if first else "repair")
    cache = machine / rt.UPLOAD
    cache.mkdir(parents=True)
    rt._write(cache / rt.MARKER, dict(schema=1, product=rt.PRODUCT, robot_id=ROBOT))
    upload = cache / ("1" * 32 + ".zip")
    shutil.copy(default_bundle_path(), upload)
    monkeypatch.setattr(rt.platform, "machine", lambda: "aarch64")
    is_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda self: str(self) == "/opt/ros/jazzy/setup.bash" or is_file(self)
    )

    def simulate_arm(args, **kwargs):
        current = Path(args[0]).parents[2]
        if "install" in args:
            assert "--no-index" in args and "--no-compile" in args and "--ignore-installed" in args
            dest = current / ".venv/lib/python3.12/site-packages"
            for path in (current / "wheelhouse").glob("*.whl"):
                if not path.name.startswith("pip-"):
                    with zipfile.ZipFile(path) as wheel:
                        wheel.extractall(dest)
        elif "profile_json" in args[4]:
            rt._write(current / "profile.json", dict(robot_id=ROBOT))
        else:
            assert "RobotProfile" in args[4]

    monkeypatch.setattr(rt.subprocess, "run", simulate_arm)
    monkeypatch.setattr(rt, "_start", lambda *args, **kwargs: running(monkeypatch))
    after = rt.main(
        dict(
            action="maintenance-apply",
            robot_id=ROBOT,
            before=before,
            bundle_id="1" * 32,
            release=bundled(),
            enrollment=enrollment,
            bundle_sha256=DIGEST,
        ),
        _home=machine,
    )
    assert after["healthy"] and after["version"] == update.TARGET
    assert after["sn"] == SN and after["bundle_sha256"] == DIGEST
    assert not upload.exists()
    info, installed = rt._current(root)
    assert info["sample_sn"] == SN
    if first:
        assert rt._owned(root)["machine"] == enrollment["machine"]
    else:
        assert (
            installed != release
            and rt._json(installed / "observer-config.json")["ros_domain_id"] == "77"
        )
        assert (installed / "state/untouched").read_text() == "evidence"
        assert (release / "profile.json").read_bytes() == (installed / "profile.json").read_bytes()
    assert report(machine)["plan"] == "healthy"


def test_process_validation_checks_real_agent_arguments(tmp_path, monkeypatch):
    original = Path.read_bytes
    exe = tmp_path / ".venv/bin/python"
    monkeypatch.setattr(cm.os.path, "samefile", lambda a, b: b == exe)
    args = [str(exe), "-B", "-m", "rp1_robot", "agent", "--source", "ros2", "--robot-id", ROBOT]
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: "\0".join(args).encode() if self.name == "cmdline" else original(self),
    )
    cm.owned_process(tmp_path, LIVE, ROBOT)
    for index in (0, 3, 4, 8):
        previous = args[index]
        args[index] = "another"
        with pytest.raises(ValueError, match="进程"):
            cm.owned_process(tmp_path, LIVE, ROBOT)
        args[index] = previous


def test_busy_controller_and_manual_config_are_not_maintained(machine, monkeypatch):
    root, release, _ = managed(machine)
    monkeypatch.setattr(rt, "_fingerprints", lambda: ("os", None))
    with pytest.raises(ValueError, match="指纹"):
        report(machine)
    monkeypatch.setattr(rt, "_fingerprints", lambda: ("os", "hw"))
    rt._write(root / rt.MARKER, dict(schema=1, product=rt.PRODUCT, robot_id="other"))
    with pytest.raises(ValueError, match="冲突"):
        report(machine)
    rt._write(root / rt.MARKER, dict(schema=1, product=rt.PRODUCT, robot_id=ROBOT))
    (release / "scripts/calibration_runtime.py").unlink()
    (release / "scripts/calibration_runtime.py").symlink_to(release / "profile.json")
    assert report(machine)["plan"] == "defer"


def test_retries_are_bounded_and_ignore_switched_relay(monkeypatch):
    from PySide6.QtWidgets import QApplication, QLabel, QWidget

    from rp1_monitor import desktop_maintenance as desktop

    app = QApplication.instance() or QApplication([])
    window = QWidget()
    window._closing = False
    window.test_robot = None
    window.maintenance_status = QLabel()
    window.connection_label = QLabel()
    url = "http://127.0.0.1:2001"
    row = dict(maintenance=dict(plan="start", version=update.TARGET), relay_url=url)
    window.station_connections = {ROBOT: row}
    window.station_robots = SimpleNamespace(currentData=lambda: ROBOT)
    window.connection_generation = 1
    window.pending_collector_preview = (url, 1)
    window.attach_station_connection = Mock()
    driver = desktop.MaintenanceDriver(window)
    driver.current = (ROBOT, url, None)
    monkeypatch.setattr(desktop.time, "monotonic", lambda: 10)
    for delay in [5, 10, 20, 40, 80, 120, 120]:
        driver.done(dict(plan="retry", reason="offline"))
        assert driver.due[url] == delay + 10
        driver.done(dict(plan="start", version=update.TARGET))
    driver.done(dict(plan="defer", healthy=True, reason="实测 1,2,3，要求 1,2,3,7"))
    window.attach_station_connection.assert_called_once_with(row)
    assert "采集通信正常" in window.maintenance_status.text()
    assert "实测 1,2,3" in window.maintenance_status.text()
    driver.done(dict(plan="healthy"))
    assert not driver.failures and driver.due[url] == 70
    row["relay_url"] = "http://127.0.0.1:3002"
    driver.done(dict(plan="retry", reason="late"))
    assert row["maintenance"]["plan"] == "healthy"
    driver.timer.stop()
    window.close()
    app.processEvents()


def test_foreign_key_is_rejected_before_password(tmp_path, monkeypatch):
    from rp1_monitor import ssh_transport as ssh

    transport = Mock()
    transport.get_remote_server_key.return_value = paramiko.ECDSAKey.generate()
    monkeypatch.setattr(paramiko, "Transport", lambda sock: transport)
    monkeypatch.setattr(ssh.socket, "create_connection", Mock())
    with pytest.raises(ValueError, match="指纹变化"):
        ssh.SshTunnel.connect(
            "robo@mock", "fixture", tmp_path / "known_hosts", required_key="OTHER"
        )
    transport.auth_password.assert_not_called()
    assert not list(tmp_path.iterdir())
