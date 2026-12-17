"""SSH reimage recovery. Real key checks, simulated transport, collector and relay."""

from types import SimpleNamespace
from unittest.mock import Mock

import paramiko
import pytest
from fastapi.testclient import TestClient

from rp1_monitor.ssh_transport import SshTunnel, fingerprint, station_host_file
from rp1_monitor.station import create_station_app

HOST = "192.0.2.25"
ROBOT = "SIM-REIMAGE"
ENDPOINT = "/api/v1/station/connect"


@pytest.fixture
def site(tmp_path, monkeypatch):
    directory = tmp_path / "station"
    app = create_station_app(directory)
    manager = app.state.station
    old, new, other = [paramiko.ECDSAKey.generate() for _ in range(3)]
    shared, scoped = station_host_file(directory), station_host_file(directory, ROBOT)
    for path in (shared, scoped):
        keys = paramiko.HostKeys()
        keys.add(HOST, old.get_name(), old)
        keys.add("neighbor", other.get_name(), other)
        keys.save(str(path))
        path.chmod(0o600)
    wire = SimpleNamespace(robot=ROBOT, source="simulated", stage="robot_buffer", key=new)
    auth = Mock()
    monkeypatch.setattr("rp1_monitor.ssh_transport.socket.create_connection", Mock())

    def transport(sock):
        result = Mock()
        result.get_remote_server_key.return_value = wire.key
        result.auth_password = auth
        result.is_authenticated.return_value = True
        result.is_active.return_value = True
        return result

    def open_tunnel(self, transport, port):
        self.url = "http://127.0.0.1:19712"
        self.transport = transport

    monkeypatch.setattr(paramiko, "Transport", transport)
    monkeypatch.setattr(SshTunnel, "__init__", open_tunnel)
    monkeypatch.setattr(SshTunnel, "close", lambda self: self.transport.close())

    def doctor(client, method, url):
        if ":19712/" not in url:
            raise KeyError()
        return {"snapshot": {"robot_id": wire.robot, "source_kind": wire.source,
                "stream_id": "93adcf13-76eb-4db3-9375-20d91ddb5956",
                "sampled_at": "2026-12-17T00:00:00Z", "values": {}, "ages_ms": {},
                "topic_ages_ms": {}, "catalog": [], "upload": {"stage": wire.stage}}}

    monkeypatch.setattr("rp1_monitor.station.read_json", doctor)
    monkeypatch.setattr(manager, "_start_relay", Mock())
    headers = {"Authorization": "Bearer " + (directory / "viewer-token.txt").read_text().strip(),
               "X-RP1-Station-Token": (directory / "station-token.txt").read_text().strip()}
    with TestClient(app, base_url="http://127.0.0.1:18980", headers=headers) as client:
        def connect(**options):
            return client.post(ENDPOINT, json={"target": "robo@" + HOST, "password": "sim-only", **options})

        yield SimpleNamespace(manager=manager, shared=shared, scoped=scoped, old=old, new=new,
                              other=other, wire=wire, auth=auth, connect=connect,
                              approval={"confirmed_fingerprint": fingerprint(new),
                                        "previous_fingerprint": fingerprint(old)})


@pytest.mark.parametrize("expected", [None, ROBOT])
def test_reimage_requires_distinct_approval_then_repairs_both_records(site, expected):
    for value in ("", fingerprint(site.new)):
        response = site.connect(expected_robot_id=expected, confirmed_fingerprint=value)
        assert response.status_code == 200
        prompt = response.json()
        assert prompt["status"] == "host_key_changed" and prompt["host"] == HOST
        assert prompt["previous_fingerprint"] == fingerprint(site.old)
        assert prompt["fingerprint"] == fingerprint(site.new)
        assert not prompt["authenticated"]
        assert "sim-only" not in response.text
        site.auth.assert_not_called()
    result = site.connect(expected_robot_id=expected, **site.approval).json()
    assert result["status"] == "connected" and result["scoped_host"]
    for path in (site.shared, site.scoped):
        saved = paramiko.HostKeys(str(path))
        assert saved.check(HOST, site.new) and not saved.check(HOST, site.old)
        assert saved.check("neighbor", site.other)
        assert path.stat().st_mode & 0o777 == 0o600
    site.manager.disconnect(ROBOT)
    assert site.connect(expected_robot_id=None if expected else ROBOT).json()["status"] == "connected"


@pytest.mark.parametrize("failure", ["new_changed", "old_changed", "password", "id", "stage", "source", "relay"])
def test_reimage_failure_preserves_files(site, failure):
    approval = site.approval
    if failure == "new_changed":
        site.wire.key = site.other
    elif failure == "old_changed":
        approval["previous_fingerprint"] = fingerprint(site.other)
    elif failure == "password":
        site.auth.side_effect = paramiko.AuthenticationException()
    elif failure == "id":
        site.wire.robot = "SIM-OTHER"
    elif failure == "stage":
        site.wire.stage = "upper_computer"
    elif failure == "source":
        site.wire.source = "ros2"
    else:
        site.manager._start_relay.side_effect = ValueError("relay failed")
    original = [path.read_bytes() for path in (site.shared, site.scoped)]
    result = site.connect(expected_robot_id=ROBOT if failure == "id" else None, **approval)
    assert result.json().get("status") != "connected"
    assert original == [path.read_bytes() for path in (site.shared, site.scoped)]
    assert not site.manager.connections
    if failure in ("new_changed", "old_changed"):
        site.auth.assert_not_called()


def test_same_address_other_robot_does_not_replace_its_pin(site):
    site.wire.robot = "SIM-OTHER"
    assert site.connect(**site.approval).json()["status"] == "connected"
    assert paramiko.HostKeys(str(site.scoped)).check(HOST, site.old)
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.new)
    site.manager.disconnect("SIM-OTHER")
    site.wire.robot = ROBOT
    site.wire.key = site.old
    assert site.connect(expected_robot_id=ROBOT).json()["status"] == "connected"
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.new)


def test_previously_updated_address_with_stale_robot_pin(site):
    saved = paramiko.HostKeys(str(site.shared))
    saved.add(HOST, site.new.get_name(), site.new)
    saved.save(str(site.shared))
    result = site.connect().json()
    assert result["status"] == "host_key_changed" and result["authenticated"]
    assert result["robot_id"] == ROBOT
    assert paramiko.HostKeys(str(site.scoped)).check(HOST, site.old)
    assert site.connect(expected_robot_id=result["robot_id"], **site.approval).json()["status"] == "connected"


def test_missing_address_with_existing_robot_pin(site):
    site.shared.write_text("")
    result = site.connect(confirmed_fingerprint=fingerprint(site.new)).json()
    assert result["status"] == "host_key_changed" and result["authenticated"]
    assert site.connect(expected_robot_id=result["robot_id"], **site.approval).json()["status"] == "connected"
    site.manager.disconnect(ROBOT)
    assert site.connect().json()["status"] == "connected"


def offline_receiver(site):
    site.wire.key = site.old
    assert site.connect().json()["status"] == "connected"
    old = site.manager.connections[ROBOT]
    old.tunnel.transport.is_active.return_value = False
    site.wire.key = site.new
    return old


@pytest.mark.parametrize("replacement", [ROBOT, "SIM-OTHER"])
def test_dead_receiver_allows_verified_reconnection_after_address_removal(site, replacement):
    old = offline_receiver(site)
    old_transport = old.tunnel.transport
    site.wire.robot = replacement
    site.shared.write_text("")
    assert site.connect().json()["status"] == "host_key_required"
    assert site.manager.connections[ROBOT] is old
    answer = site.connect(confirmed_fingerprint=fingerprint(site.new)).json()
    if replacement == ROBOT:
        assert answer["status"] == "host_key_changed" and answer["robot_id"] == ROBOT
        assert site.manager.connections[ROBOT] is old
        old.tunnel.transport.close.assert_not_called()
        answer = site.connect(expected_robot_id=ROBOT, **site.approval).json()
    assert answer["status"] == "connected"
    assert list(site.manager.connections) == [replacement]
    old_transport.close.assert_called_once()
    assert old.tunnel is None
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.new)
    assert paramiko.HostKeys(str(site.scoped)).check(HOST, site.new if replacement == ROBOT else site.old)


@pytest.mark.parametrize("blocker", ["live", "busy", "recording", "pending_windows", "review_windows", "board"])
def test_reimage_never_replaces_in_use_receiver(site, blocker, monkeypatch):
    old = offline_receiver(site)
    if blocker == "live":
        old.tunnel.transport.is_active.return_value = True
    elif blocker == "busy":
        old.deploy_lock.acquire()
    elif blocker == "recording":
        monkeypatch.setattr(site.manager.recorder, "state", lambda rid: {"active": {"robot_id": rid}})
    else:
        old.relay_server = Mock()
        runtime = old.relay_server.config.app.state.runtime
        runtime.spool.status.return_value = {k: int(k == blocker) for k in ("pending_windows", "review_windows")}
        runtime.board_journal.pending.return_value = [{}] if blocker == "board" else []
    try:
        answer = site.connect(**site.approval)
        assert answer.status_code == 422
        assert site.manager.connections[ROBOT] is old
        old.tunnel.transport.close.assert_not_called()
        assert all(paramiko.HostKeys(str(f)).check(HOST, site.old) for f in (site.shared, site.scoped))
    finally:
        if blocker == "busy":
            old.deploy_lock.release()
        old.relay_server = None


def test_changed_key_does_not_authorize_collector_actions(site, monkeypatch):
    from rp1_monitor.collector_manager import CollectorManager
    from rp1_monitor.ssh_transport import HostKeyChanged

    calls = Mock(return_value={"installed": False, "running": False})
    monkeypatch.setattr(CollectorManager, "_request", calls)

    def manager(**options):
        return CollectorManager("robo@" + HOST, "sim-only", site.shared, **options)

    with pytest.raises(HostKeyChanged):
        manager().run("start", robot_id=ROBOT)
    with pytest.raises(ValueError, match="刷新状态"):
        manager(**site.approval).run("start", robot_id=ROBOT)
    site.auth.assert_not_called()
    calls.assert_not_called()
    calls.return_value = {"installed": True, "robot_id": "SIM-OTHER"}
    with pytest.raises(ValueError, match="身份"):
        manager(**site.approval).run("status", robot_id=ROBOT)
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.old)
    calls.return_value = {"installed": False, "running": False}
    assert not manager(**site.approval).run("status")["installed"]
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.new)
    assert paramiko.HostKeys(str(site.scoped)).check(HOST, site.old)
    assert all(call.args == ({"action": "status"},) for call in calls.call_args_list)


def test_concurrent_pin_update_is_not_lost(site):
    saved = paramiko.HostKeys(str(site.shared))
    saved.add(HOST, site.other.get_name(), site.other)
    site.manager._start_relay.side_effect = lambda *_: saved.save(str(site.shared))
    response = site.connect(**site.approval)
    assert response.status_code == 422 and "记录已更新" in response.json()["detail"]
    assert not site.manager.connections
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.other)
    assert paramiko.HostKeys(str(site.scoped)).check(HOST, site.old)


def test_second_pin_write_failure_restores_first(site, monkeypatch):
    from pathlib import Path

    before = [path.read_bytes() for path in (site.shared, site.scoped)]
    replace = Path.replace

    def fail_second(self, other):
        if other == site.scoped:
            raise OSError("test-only disk failure")
        return replace(self, other)

    monkeypatch.setattr(Path, "replace", fail_second)
    response = site.connect(**site.approval)
    assert response.status_code == 503 and "诊断编号" in response.json()["detail"]
    assert not site.manager.connections
    assert before == [path.read_bytes() for path in (site.shared, site.scoped)]


def test_key_algorithm_change_preserves_aliases_and_nondefault_ports(site):
    host = f"[{HOST}]:2222"
    site.shared.write_text(f"{host},alias {site.old.get_name()} {site.old.get_base64()}\n"
                           f"{HOST} {site.other.get_name()} {site.other.get_base64()}\n")
    site.wire.key = paramiko.RSAKey.generate(2048)
    prompt = site.connect(ssh_port=2222).json()
    assert prompt["host"] == host
    result = site.connect(ssh_port=2222, confirmed_fingerprint=prompt["fingerprint"],
                          previous_fingerprint=prompt["previous_fingerprint"])
    assert result.json()["status"] == "connected"
    keys = paramiko.HostKeys(str(site.shared))
    assert keys.check(host, site.wire.key) and not keys.check(host, site.old)
    assert keys.check("alias", site.old) and keys.check(HOST, site.other)


def test_two_different_old_pins_need_separate_approval_only_once(site):
    saved = paramiko.HostKeys(str(site.scoped))
    saved.add(HOST, site.other.get_name(), site.other)
    saved.save(str(site.scoped))
    prompt = site.connect(**site.approval).json()
    assert prompt["status"] == "host_key_changed" and prompt["authenticated"]
    assert prompt["previous_fingerprint"] == fingerprint(site.other)
    assert paramiko.HostKeys(str(site.shared)).check(HOST, site.old)
    result = site.connect(expected_robot_id=ROBOT, previous_address_fingerprint=fingerprint(site.old),
                          previous_fingerprint=prompt["previous_fingerprint"],
                          confirmed_fingerprint=prompt["fingerprint"])
    assert result.json()["status"] == "connected"
    site.manager.disconnect(ROBOT)
    assert site.connect().json()["status"] == "connected"
    assert paramiko.HostKeys(str(site.scoped)).check(HOST, site.new)
