"""Linux head mirror. All adb/scrcpy processes are local fixtures and use no network."""
import json
import os
import shutil
import subprocess
import sys
import time

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from rp1_monitor import head_mirror, head_versions
from rp1_monitor.app_shell import AppMonitorWindow
from rp1_monitor.desktop_factory import FactoryPanel

TARGET = "192.168.137.3:5555"
STUB = r'''
import json, os, sys, time
from pathlib import Path
root = Path(__file__).parent
tool = Path(__file__).name
mode = (root / "mode").read_text()
args = sys.argv[1:]
with open(root / "calls", "a") as log:
    print(json.dumps([tool, *args]), file=log)
if tool == "scrcpy":
    assert os.environ["ADB"] == str(root / "adb")
    assert os.environ["SCRCPY_SERVER_PATH"] == str(root / "scrcpy-server")
    if mode == "failed_window":
        sys.exit(3)
    if mode == "hold":
        time.sleep(12)
    sys.exit(0)
if args[0] == "connect":
    if mode == "unreachable":
        print("failed to connect to " + args[1])
    elif mode == "unauthorized":
        print("failed to authenticate to " + args[1])
    elif mode == "slow":
        time.sleep(12)
    else:
        prefix = "already " if mode == "stale" and not (root / "fresh").exists() else ""
        print(prefix + "connected to " + args[1])
elif args[0] == "disconnect":
    (root / "fresh").touch()
elif args[-1] == "true":
    sys.exit(1)
elif mode == "missing":
    sys.exit(127)
elif mode == "busy":
    sys.exit(1)
'''


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    path = tmp_path / "模拟 工位" / "rp1-head"
    tools = path.parent / "head-tools"
    tools.mkdir(parents=True)
    shutil.copyfile(head_mirror.__file__, path)
    for command in ("adb", "scrcpy"):
        tool = tools / command
        tool.write_text(f"#!{sys.executable}\n" + STUB)
        tool.chmod(0o700)
    (tools / "scrcpy-server").touch()
    (tools / "mode").write_text("ok")
    monkeypatch.setattr(head_mirror, "__file__", str(path))
    return path


def mode(path, value):
    (path.parent / "head-tools" / "mode").write_text(value)


def calls(path):
    log = path.parent / "head-tools" / "calls"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def run(path, *args):
    return subprocess.run([sys.executable, "-I", str(path), *args], text=True, capture_output=True, timeout=5)


def wait(condition, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until and not condition():
        QTest.qWait(15)
    assert condition()


def test_standalone_and_legacy_syntax_use_only_current_address(launcher):
    assert head_mirror.DEFAULT_IP == head_versions.HEAD_IP
    for args, target in (((), TARGET), (("--toolkit", "10.0.0.8"), "10.0.0.8:5555")):
        result = run(launcher, *args)
        assert result.returncode == 0, result
        connect, toolkit, mirror = calls(launcher)[-3:]
        assert connect == ["adb", "connect", target]
        assert toolkit == ["adb", "-s", target, "shell", "exec /usr/bin/roboparty-head-toolkit ui"]
        assert mirror[:3] == ["scrcpy", "-s", target]
        assert {"--no-power-on", "--no-audio", "--keyboard=disabled", "--no-clipboard-autosync"} <= set(mirror)


def test_stale_same_ip_reconnect_is_scoped_and_launches_once(launcher):
    mode(launcher, "stale")
    assert run(launcher).returncode == 0
    assert calls(launcher)[:-1] == [
        ["adb", "connect", TARGET],
        ["adb", "-s", TARGET, "shell", "true"],
        ["adb", "disconnect", TARGET],
        ["adb", "connect", TARGET],
        ["adb", "-s", TARGET, "shell", head_mirror.TOOLKIT],
    ]


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.137.4", "192.168.137.250", "10.0.0.1; echo fake"])
def test_bad_targets_do_not_launch_adb(launcher, address):
    assert run(launcher, address).returncode
    assert not calls(launcher)


def test_missing_local_client_never_starts_toolkit(launcher):
    (launcher.parent / "head-tools" / "scrcpy").chmod(0o600)
    failed = run(launcher)
    assert failed.returncode and "完整解压" in failed.stdout
    assert not calls(launcher)


def test_already_connected_responding_head_is_not_disconnected(monkeypatch):
    trace = []

    def client(_env, *args, **kwargs):
        trace.append(args)
        return subprocess.CompletedProcess(args, 0, f"already connected to {TARGET}\n".encode())

    monkeypatch.setattr(head_mirror, "_adb", client)
    head_mirror._open_ui({}, TARGET)
    assert trace == [("connect", TARGET), ("-s", TARGET, "shell", "true"),
                     ("-s", TARGET, "shell", head_mirror.TOOLKIT)]


@pytest.mark.parametrize("state,label", [("missing", "缺少工具箱"), ("busy", "其他测试"),
                                         ("unreachable", "无法连接"), ("unauthorized", "授权"),
                                         ("failed_window", "中断")])
def test_no_false_success_and_error_recovery(launcher, state, label, tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "", tmp_path / "factory")
    session = panel.head_mirror
    try:
        mode(launcher, state)
        session.open(head_versions.HEAD_IP)
        wait(lambda: session.process is None)
        assert label in session.message and "诊断编号" in session.message
        if state != "failed_window":
            assert not any(step[0] == "scrcpy" for step in calls(launcher))
        mode(launcher, "ok")
        session.open(head_versions.HEAD_IP)
        wait(lambda: session.process is None)
        assert "已关闭" in session.message
    finally:
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_settings_then_sys016_one_window_replace_robot_and_shutdown(launcher, tmp_path):
    app = QApplication.instance() or QApplication([])
    window = AppMonitorWindow("http://127.0.0.1:9305", factory_directory=tmp_path / "factory")
    panel = window.factory_panel
    shared = panel.head_mirror
    controls = window.head_mirror_controls
    mode(launcher, "hold")
    try:
        assert not panel.sn
        controls.open_button.click()
        controls.open_button.click()
        wait(lambda: len(calls(launcher)) == 3 and not shared.opening)
        initial = shared.process.processId()
        assert initial and TARGET in calls(launcher)[-1]
        panel.model.setCurrentIndex(2)
        panel.sn_edit.setEditText("SIMULATED-A")
        panel.open_sn()
        panel.open_head_checks()
        page = panel.workbench.head_page
        assert page.mirror_controls.session is shared
        page.address.setText("10.0.2.23")
        page.mirror_controls.open_button.click()
        wait(lambda: len(calls(launcher)) == 6 and not shared.opening)
        assert calls(launcher)[-1][2] == "10.0.2.23:5555"
        with pytest.raises(ProcessLookupError):
            os.kill(initial, 0)
        assert not page.snapshot["history"]
        panel.store.set_model_dof("SIMULATED-B", 28, interactive_head=True)
        panel.activate_sn("SIMULATED-B")
        assert shared.process is None and page.address.text() == head_versions.HEAD_IP
        assert not page.snapshot["history"]
        page.mirror_controls.open_button.click()
        wait(lambda: len(calls(launcher)) == 9 and not shared.opening)
        assert calls(launcher)[-1][2] == TARGET
        assert panel.shutdown() and shared.process is None
    finally:
        shared.stop()
        window.close()
        app.processEvents()


def test_cancel_during_connect_stops_before_toolkit_and_ignores_late_events(launcher, tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "", tmp_path / "factory")
    session = panel.head_mirror
    try:
        mode(launcher, "slow")
        session.open(head_versions.HEAD_IP)
        wait(lambda: bool(calls(launcher)))
        assert session.opening
        session.stop()
        QTest.qWait(40)
        assert session.process is None and calls(launcher) == [["adb", "connect", TARGET]]
        mode(launcher, "ok")
        session.open(head_versions.HEAD_IP)
        wait(lambda: session.process is None)
        assert len(calls(launcher)) == 4
    finally:
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()
