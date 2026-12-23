import hashlib
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rp1_monitor import __version__, update_commands
from rp1_monitor.update_commands import LAUNCHER, PYTHON, install_command, station_idle


def test_command_argument_integrity(tmp_path):
    root = tmp_path / "cache' $(touch BAD)"
    file = root / "releases" / "candidate 1.deb"
    file.parent.mkdir(parents=True)
    file.touch()
    release = SimpleNamespace(version=__version__, sha256="a" * 64)
    command = install_command(SimpleNamespace(path=file, cache_root=root, release=release), factory=True)
    assert command.startswith(PYTHON + " ")
    output = subprocess.run(["/bin/sh", "-c", "printf '%s\\n' " + command], cwd=tmp_path, check=True,
                            capture_output=True, text=True)
    assert output.stdout.splitlines() == shlex.split(command) == [
        PYTHON, "-I", "-m", "rp1_monitor.update_commands", str(file), __version__, release.sha256, "factory"]
    assert not (tmp_path / "BAD").exists()
    for bad in (Path("rel.deb"), tmp_path / "outside.deb", root / "releases/old.txt", root / "releases/x\n.deb"):
        with pytest.raises(ValueError):
            install_command(SimpleNamespace(path=bad, cache_root=root))


@pytest.mark.parametrize("case", ["desktop", "factory", "apt", "cancel", "stale", "digest", "open", "reopened", "root"])
def test_reopen_only_verified_installation(tmp_path, monkeypatch, case):
    package = tmp_path / "test pack.deb"
    package.write_bytes(b"fixture")
    monkeypatch.setenv("DISPLAY", ":123")
    monkeypatch.setenv("RP1_MONITOR_HOME", str(tmp_path))
    monkeypatch.setattr(update_commands.os, "geteuid", lambda: 0 if case == "root" else 1234)
    monkeypatch.setattr(update_commands, "legacy_desktop_is_open", Mock(side_effect=[case == "open", case == "reopened"]))
    monkeypatch.setattr(update_commands, "package_fields", lambda path: {
        "Package": "rp1-monitor-app", "Version": __version__, "Architecture": "amd64"})
    install = Mock(side_effect=subprocess.CalledProcessError(1, "apt") if case == "apt" else None)
    installed = "install ok installed " + ("old" if case == "cancel" else __version__)
    launch = Mock()
    monkeypatch.setattr(subprocess, "run", install)
    monkeypatch.setattr(subprocess, "check_output", Mock(side_effect=[installed, "old" if case == "stale" else __version__]))
    monkeypatch.setattr(subprocess, "Popen", launch)
    digest = "0" * 64 if case == "digest" else hashlib.sha256(package.read_bytes()).hexdigest()
    mode = "factory" if case == "factory" else "desktop"
    if case in {"factory", "desktop", "reopened"}:
        update_commands.install_and_reopen(package, __version__, digest, mode)
    else:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            update_commands.install_and_reopen(package, __version__, digest, mode)
    if case in {"open", "root", "digest"}:
        install.assert_not_called()
    else:
        install.assert_called_once_with(["/usr/bin/sudo", "/usr/bin/apt", "install", str(package)], check=True)
    if case in {"factory", "desktop"}:
        assert launch.call_count == 1 and launch.call_args.args[0] == [LAUNCHER, mode]
        assert launch.call_args.kwargs["start_new_session"]
    else:
        launch.assert_not_called()


def idle_station():
    return dict(mode="local_station", connected=False, connections=[], recording=dict(
        active=None, active_recordings=[], total_pending_samples=0, pending_stops=0, legacy_pending_samples=0))


def test_preserve_busy_or_unverified_station():
    state = idle_station()
    assert station_idle(state)
    assert not station_idle({})
    assert not station_idle(dict(state, connections=[{"connected": False}]))
    for key in ("active_recordings", "pending_stops", "total_pending_samples", "total_pending_stops", "legacy_pending_samples"):
        assert not station_idle(dict(state, recording={**state["recording"], key: 1}))


def test_idle_station_upgrade_only_terminates_our_test_process(tmp_path, monkeypatch):
    from rp1_monitor.station import _replace_idle_station

    monkeypatch.setattr("rp1_monitor.workbench_activity.legacy_desktop_is_open", lambda: False)
    # An inert fixture owns a temporary lock. It cannot start a real station or access the network.
    module = tmp_path / "rp1_monitor"
    module.mkdir()
    (module / "__init__.py").touch()
    (module / "__main__.py").write_text(
        "import sys, fcntl\nf=open('station.lock','a')\nfcntl.flock(f,fcntl.LOCK_EX)\n"
        "print('ready',flush=True)\nsys.stdin.readline()\n")
    args = [sys.executable, "-m", "rp1_monitor", "station", "--state-dir", str(tmp_path), "--port", "19191"]
    with subprocess.Popen(args, cwd=tmp_path, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            assert not _replace_idle_station(tmp_path, 19192, idle_station)
            assert not _replace_idle_station(tmp_path, 19191, lambda: dict(idle_station(), app_version=__version__))
            assert not _replace_idle_station(tmp_path, 19191, lambda: dict(idle_station(), connections=[{}]))
            assert child.poll() is None
            assert _replace_idle_station(tmp_path, 19191, idle_station)
            assert child.wait(timeout=2) == -15
        finally:
            if child.poll() is None:
                child.communicate(input="done\n", timeout=5)
