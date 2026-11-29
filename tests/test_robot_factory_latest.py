import fcntl
import os
import shlex
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rp1_monitor import collector_runtime as remote
from rp1_monitor.factory_client import FactoryClient
from rp1_monitor.station import StationConnection, create_station_app


def install(home, sn="样品-A"):
    root = home / remote.MANAGED
    name = "f" * 32
    (root / "releases" / name).mkdir(parents=True)
    remote._write(root / remote.MARKER, {"product": remote.PRODUCT, "schema": 1, "robot_id": "RP-1"})
    remote._write(root / "installation.json", {"release": name, "version": "1", "robot_id": "RP-1",
                                               "sample_sn": sn})
    return root


def entry(key, identifier, stamp, verdict="通过"):
    return {"row_key": key, "record_id": identifier, "observed_at": stamp,
            "row": {"row_key": key, "sample_id": "样品-A", "robot_id": "RP-1", "source_kind": "human",
                    "verdict": verdict, "actual_result": "测试用记录"}}


def exchange(home, entries=(), **binding):
    return remote.main(dict({"action": "factory-latest", "robot_id": "RP-1", "sn": "样品-A"},
                            entries=list(entries), **binding), _home=home)


def test_read_merge_and_retry_saved_subitems(tmp_path):
    install(tmp_path)
    assert exchange(tmp_path, sn=None)["entries"] == []
    earlier = entry("SYS-001/RP002", "one", "2026-01-01T02:30:00+08:00")
    parent = entry("SYS-001", "parent", "2026-01-01T02:30:00+08:00")
    latest = entry("SYS-001/RP002", "two", "2026-01-01T02:10:00Z", "不通过")
    interrupted = entry("SYS-010/running", "three", "2026-01-01T10:15:00+08:00", "中断")

    exchange(tmp_path, [earlier, parent])
    exchange(tmp_path, [interrupted, latest])
    expected = [parent, latest, interrupted]
    assert exchange(tmp_path, [earlier, latest])["entries"] == expected
    archive, = (tmp_path / remote._LATEST_DIRECTORY).iterdir()
    before = archive.stat().st_ino
    assert exchange(tmp_path, [latest])["entries"] == expected
    assert archive.stat().st_ino == before
    same_time = dict(latest, observed_at="2026-01-01T10:10:00+08:00", record_id="zzz")
    assert exchange(tmp_path, [same_time, latest])["entries"][1] == same_time


def test_sample_changes_and_failed_batch_leave_old_archive_intact(tmp_path):
    root = install(tmp_path)
    ok = entry("SYS-010/walking", "first", "2026-01-01T02:30:00Z")
    exchange(tmp_path, [ok])
    new = entry("SYS-010/running", "second", "2026-01-01T02:30:00Z")
    for invalid in (dict(ok, row=dict(ok["row"], verdict="不通过")),
                    dict(ok, row=dict(ok["row"], sample_id="别的样品")),
                    dict(ok, row=dict(ok["row"], robot_id="OTHER")),
                    dict(ok, row=dict(ok["row"], source_kind="simulated")),
                    dict(ok, row=dict(ok["row"], verdict="未测试")),
                    dict(ok, observed_at="2026-01-01T02:30:00")):
        with pytest.raises(ValueError):
            exchange(tmp_path, [new, invalid])
        assert exchange(tmp_path)["entries"] == [ok]

    def bind(sn):
        remote._write(root / "installation.json", {**remote._json(root / "installation.json"), "sample_sn": sn})

    bind("样品-B")
    with pytest.raises(ValueError, match="SN"):
        exchange(tmp_path, [new])
    with pytest.raises(ValueError, match="SN"):
        exchange(tmp_path, [new], sn=None)
    assert exchange(tmp_path, sn=None) == {"robot_id": "RP-1", "sn": "样品-B", "entries": []}
    bind("样品-A")
    assert exchange(tmp_path, sn=None)["entries"] == [ok]

    with (root.parent / ".rp1-collector-managed.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="管理操作"):
            exchange(tmp_path, [new])
    with pytest.raises(ValueError, match="机器人编号"):
        exchange(tmp_path, robot_id="WRONG")
    remote.main({"action": "uninstall", "robot_id": "RP-1", "confirm_delete": True}, _home=tmp_path)
    assert exchange(tmp_path, sn=None)["sn"] is None
    install(tmp_path)
    assert exchange(tmp_path)["entries"] == [ok]


class RobotChannel:
    """Execute exactly the installed ordinary-user SSH helper in an isolated home."""
    def __init__(self, home):
        self.home = home
        self.output = b""

    def settimeout(self, _seconds):
        pass

    def exec_command(self, command):
        self.command = shlex.split(command)

    def sendall(self, body):
        self.body = body

    def shutdown_write(self):
        proc = subprocess.run(self.command, input=self.body, capture_output=True, timeout=8,
                              env={**os.environ, "HOME": str(self.home)})
        assert proc.returncode == 0 and not proc.stderr
        self.output = proc.stdout

    def recv_ready(self):
        return bool(self.output)

    def recv(self, size):
        data, self.output = self.output[:size], self.output[size:]
        return data

    def recv_stderr_ready(self):
        return False

    def exit_status_ready(self):
        return True

    def recv_exit_status(self):
        return 0

    def close(self):
        pass


def test_two_station_endpoints_read_same_robot_after_reconnect(tmp_path, monkeypatch):
    home = tmp_path / "remote"
    install(home)
    identity = {"robot_id": "RP-1", "source_kind": "ros2"}
    monkeypatch.setattr(FactoryClient, "probe", lambda client: dict(identity))
    relay = "http://127.0.0.1:12345"
    path = "/api/v1/station/factory-latest"
    entry_one = entry("SYS-013/left", "hand-1", "2026-01-01T01:00:00Z", "中断")
    entry_one["row"]["source_kind"] = "socketcan"
    body = {"robot_id": "RP-1", "relay_url": relay}

    def pc(name):
        directory = tmp_path / name
        app = create_station_app(directory)
        transport = SimpleNamespace(is_active=lambda: True, open_session=lambda timeout: RobotChannel(home))
        tunnel = SimpleNamespace(url="http://127.0.0.1:22222", transport=transport)
        app.state.station.connections["RP-1"] = StationConnection(
            tunnel, dict(identity), "tech@mock-robot", ("mock-robot", 22, 8891), relay_url=relay)
        credentials = {"Authorization": "Bearer " + (directory / "viewer-token.txt").read_text().strip(),
                       "X-RP1-Station-Token": (directory / "station-token.txt").read_text().strip()}
        return TestClient(app, base_url="http://127.0.0.1:18980"), credentials

    first, auth = pc("first")
    query = dict(body, sn="样品-A", entries=[entry_one])
    assert first.post(path, json=query, headers={"Authorization": auth["Authorization"]}).status_code == 403
    assert first.post(path, json=query, headers=dict(auth, Origin="http://127.0.0.1:18980")).status_code == 403
    assert first.post(path, json=query, headers=auth).json()["entries"] == [entry_one]
    second, auth2 = pc("second")
    assert second.post(path, json=body, headers=auth2).json() == {
        "robot_id": "RP-1", "sn": "样品-A", "entries": [entry_one]}
    identity["source_kind"] = "simulated"
    mismatch = second.post(path, json=body, headers=auth2)
    assert mismatch.status_code == 409 and "诊断编号" in mismatch.json()["detail"]
