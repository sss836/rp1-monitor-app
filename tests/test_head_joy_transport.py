"""Only loopback TestClient, synthetic time and stub ROS, SSH and ADB bindings."""
import asyncio
import json
import shlex
import sys
import threading
import time
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from gamepad_fixtures import sample
from test_interactive_head import ROBOT, VERSIONS, _fake_tunnel

from rp1_monitor import head_gamepad as pad
from rp1_monitor import head_gamepad_io as io
from rp1_monitor import head_joy_rk as rk
from rp1_monitor import head_versions as reader
from rp1_monitor.deploy_policy import station_headers


def wire(packet):
    return json.dumps(packet).encode() + b"\n"


def test_split_joy_messages_and_only_approved_status_fields():
    raw = wire(sample(1))
    out = list(io._lines("rk", [raw[:16], raw[16:] + wire(dict(t=2, status="idle"))]))
    assert out == [sample(1), dict(t=2, status="idle")]
    for chunk in [b"x" * 1025, wire(dict(t=2, status="absent")), wire({"a": [], "b": []}),
                  wire(dict(t=1, status="idle", injected=True)), wire(dict(t=1, status="secret"))]:
        with pytest.raises(ValueError):
            list(io._lines("rk", [chunk]))


def test_only_fixed_nx_device_and_read_only_evdev(monkeypatch):
    seen = []
    closed = []
    signal = wire(sample(2, "lb", optional=[]))

    class Child:
        def poll(self):
            return None

        def terminate(self):
            closed.append("terminate")

        def wait(self, timeout):
            closed.append(timeout)

    def popen(cmd, **_kwargs):
        seen.append(cmd)
        return nullcontext(Child())

    monkeypatch.setattr(io.subprocess, "Popen", popen)
    monkeypatch.setattr(io, "_nx_chunks", lambda proc: iter([signal]))
    assert list(io.nx_samples(VERSIONS["nx"]))[0]["b"][4] == 1
    assert closed == ["terminate", 1] and len(seen) == 1
    assert seen[0][1:5] == ["-s", "192.168.137.4:5555", "shell", "-T"]
    shell = seen[0][-1]
    assert "device-tree/model" in shell and "Jetson Orin NX" in shell
    assert "EVIOCGKEY" in shell and "EVIOCGRAB" not in shell and "socket." not in shell
    compile(shlex.split(shell)[-1], "<nx>", "exec")
    with pytest.raises(ValueError):
        list(io.nx_samples({**VERSIONS["nx"], "address": "192.168.137.3"}))
    assert len(seen) == 1


def test_authenticated_ssh_closes_channel_without_any_control(monkeypatch):
    _state, commands, tunnel = _fake_tunnel(monkeypatch)
    channel = tunnel.transport.open_session(timeout=4)
    calls = []
    channel.recv = lambda _: wire(sample(11, "y"))
    channel.close = lambda: calls.append("closed")
    tunnel.transport.open_session = lambda **_: channel
    stream = io.main_samples(dict(robot_id=ROBOT, tunnel=tunnel))
    assert next(stream) == sample(11, "y")
    stream.close()
    assert calls == ["closed"] and len(commands) == 1
    command = shlex.split(commands[0])
    assert "source /opt/ros/jazzy/setup.bash" in command[2]
    assert 'create_subscription(Joy, "/joy"' in command[-1]
    compile(command[-1], "<rk>", "exec")
    assert all(word not in command[-1] for word in ("create_publisher", "create_client", ".publish(", "sudo", "socket."))
    with pytest.raises(ValueError, match="身份"):
        list(io.ssh_samples(tunnel, "OTHER"))
    assert len(commands) == 1


def test_ros_subscriber_real_callback_contract_no_ros_writer(monkeypatch):
    events = []
    life = []
    node = SimpleNamespace(count_publishers=lambda topic: 1, destroy_node=lambda: life.append("closed"))
    joy = object()

    def subscribe(kind, topic, receive, qos):
        assert (kind, topic, qos) == (joy, "/joy", "sensor")
        node.callback = receive

    node.create_subscription = subscribe

    def spin(n, **kwargs):
        n.callback(SimpleNamespace(axes=sample(1)["a"], buttons=sample(1, "x")["b"]))
        n.callback(SimpleNamespace(axes=[0] * 6, buttons=[0] * 15))
        n.count_publishers = lambda _: 2
        n.callback(SimpleNamespace(axes=sample(1)["a"], buttons=sample(1)["b"]))

    def ok():
        life.append("tick")
        return life.count("tick") != 2

    monkeypatch.setattr(rk.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="robo"))
    monkeypatch.setattr(rk, "emit", events.append)
    stub = SimpleNamespace(create_node=lambda *a, **kw: node, spin_once=spin, ok=ok,
                           init=lambda args: None, shutdown=lambda: life.append("shutdown"))
    monkeypatch.setitem(sys.modules, "rclpy", stub)
    monkeypatch.setitem(sys.modules, "rclpy.qos", SimpleNamespace(qos_profile_sensor_data="sensor"))
    monkeypatch.setitem(sys.modules, "sensor_msgs.msg", SimpleNamespace(Joy=joy))
    rk.main()
    assert events == [dict(a=sample(1)["a"], b=sample(1, "x")["b"]), {"status": "layout"}]
    assert "closed" in life and "shutdown" in life


def test_station_stream_native_only_no_user_command_and_stops_on_rebind(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from rp1_monitor.station import StationConnection, create_station_app

    folder = tmp_path / "station"
    app = create_station_app(folder)
    manager = app.state.station
    url = "http://127.0.0.1:18980"
    client = TestClient(app, base_url=url)
    context = dict(station_url=url, robot_id=ROBOT, station_token_file=folder / "viewer-token.txt",
                   relay_url="http://127.0.0.1:9371")
    headers = station_headers(context)
    body = dict(robot_id=ROBOT, relay_url=context["relay_url"])
    assert client.post(io.PATH, json=body).status_code == 403
    assert client.post(io.PATH, headers={"X-RP1-Station-Token": headers["X-RP1-Station-Token"]}, json=body).status_code == 401
    assert client.post(io.PATH, headers={**headers, "Origin": url}, json=body).status_code == 403
    for field in ["command", "ip", "topic"]:
        assert client.post(io.PATH, headers=headers, json={**body, field: "bad"}).status_code == 422
    assert client.post(io.PATH, headers=headers, json=body).status_code == 409
    state, _, tunnel = _fake_tunnel(monkeypatch)
    tunnel.transport.is_active = lambda: True
    connection = StationConnection(tunnel, vars(state), "robo@robot.test", ("robot.test", 22, 8891),
                                   relay_url=context["relay_url"])
    monkeypatch.setattr(manager, "connections", {ROBOT: connection})
    other = {**body, "relay_url": "http://127.0.0.1:7777"}
    assert client.post(io.PATH, headers=headers, json=other).status_code == 409
    closed = []

    def stream(current, robot):
        try:
            assert current is tunnel and robot == ROBOT
            yield sample(1, "lb")
            yield dict(t=2, status="idle")
            manager.connections.clear()
            yield sample(3, "x")
        finally:
            closed.append(True)

    monkeypatch.setattr(io, "ssh_samples", stream)
    monkeypatch.setattr(io.httpx, "Client", lambda **kwargs: nullcontext(client))
    source = io.main_samples(context)
    assert next(source) == sample(1, "lb")
    assert next(source) == dict(t=2, status="idle")
    with pytest.raises(ValueError, match="中断"):
        next(source)
    assert closed == [True]


def test_client_disconnecting_between_two_frames_closes_the_remote_read():
    from starlette.requests import ClientDisconnect

    from rp1_monitor.station import _JoyStream

    closed = []

    def frames():
        try:
            yield wire(sample(1))
            pytest.fail("reader continued after disconnect")
        finally:
            closed.append(True)

    async def send(event):
        if event["type"] == "http.response.body":
            raise OSError("client closed")

    response = _JoyStream(frames())
    with pytest.raises(ClientDisconnect):
        asyncio.run(response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send))
    assert closed == [True]


@pytest.mark.parametrize("quick", [True, False])
def test_concurrent_listener_stops_and_retains_current_gesture_only(monkeypatch, quick):
    stop, cancel = threading.Event(), threading.Event()
    paired = threading.Barrier(2, timeout=4)
    updates, closed = [], []
    monkeypatch.setattr(reader, "read", lambda *a: deepcopy(VERSIONS))
    monkeypatch.setattr(reader, "_main", lambda *_: VERSIONS["main"]["versions"])

    def source(side):
        paired.wait()
        start = time.monotonic()
        try:
            while True:
                elapsed = time.monotonic() - start
                if elapsed > 4:
                    raise TimeoutError()
                actions = ("a",) if .75 < elapsed < 1.1 else ("lx-",) if 1.4 < elapsed < 1.75 else ()
                yield sample(elapsed + (1e5 if side == "nx" else 10), *actions,
                             optional=[8, 9, 10] if side == "nx" else None)
                time.sleep(.012)
        finally:
            closed.append(side)

    def progress(view):
        updates.append(view)
        if not quick and pad.counts(view["data"])[0] == 1:
            stop.set()

    monkeypatch.setattr(io, "nx_samples", lambda info: source("nx"))
    monkeypatch.setattr(io, "main_samples", lambda ctx: source("rk"))
    _, result, error = io.run({}, reader.HEAD_IP, cancel, stop, progress, **({} if quick else {"quick": False}))
    assert sorted(closed) == ["nx", "rk"] and not error
    if quick:
        assert pad.counts(result) == (2, 0, 2) and result["end"] == "complete"
    else:
        assert pad.counts(result) == (1, 0, 25) and result["end"] == "stop"
    assert any(v["focus"] == ["a"] for v in updates)
    assert not updates[0]["data"]["rows"]  # live updates are not shared mutable state


def test_bad_version_and_cancelled_start_do_not_open_streams(monkeypatch):
    boards = deepcopy(VERSIONS)
    monkeypatch.setattr(reader, "read", lambda *a: boards)
    monkeypatch.setattr(io, "nx_samples", lambda *a: pytest.fail("should not open a device"))
    cancel = threading.Event()
    cancel.set()
    assert io.run({}, "", cancel, threading.Event(), None) is None
    cancel.clear()
    boards["main"]["versions"].pop("roboparty-rp-server")
    with pytest.raises(ValueError, match="按键表"):
        io.run({}, "", cancel, threading.Event(), None)


def test_old_frames_after_queue_delay_and_an_interrupted_input_cannot_pass(monkeypatch):
    clock = SimpleNamespace(now=20.)
    monkeypatch.setattr(io, "time", SimpleNamespace(monotonic=lambda: clock.now))
    packets = []
    for n in range(80):
        t = 20 + .02 * n
        keys = ("a",) if 35 <= n < 50 else ()
        packets.append(("nx", t, sample(t, *keys, optional=[])))
        # Old RK samples arrive increasingly late, although the channel is still open.
        stamp = t if n < 35 else 20.68 + .001 * (t - 20.68)
        packets.append(("rk", t, sample(stamp, *keys)))
    packets.append(("nx", 21.60, dict(t=21.60, status="removed")))

    def receive(timeout):
        side, clock.now, frame = packets.pop(0)
        return side, clock.now, frame

    views = []
    result, _ = io._watch(pad.Session(), SimpleNamespace(get=receive), [], threading.Event(), threading.Event(), views.append)
    assert any("延迟" in v["status"]["rk"] for v in views)
    assert not result["rows"]["a"]["rk_up"] and result["end"] == "removed"
    assert pad.verdict(result) == "incomplete"


def test_cancel_closes_both_readers_and_skips_the_save_recheck(monkeypatch):
    cancelled = threading.Event()
    closed = []

    def source(side):
        try:
            while True:
                yield sample(time.monotonic(), optional=[] if side == "nx" else None)
                time.sleep(.01)
        finally:
            closed.append(side)

    monkeypatch.setattr(io, "nx_samples", lambda info: source("nx"))
    monkeypatch.setattr(io, "main_samples", lambda ctx: source("rk"))
    monkeypatch.setattr(reader, "read", lambda *args: deepcopy(VERSIONS))
    monkeypatch.setattr(reader, "_main", lambda *_: pytest.fail("cancelled test must not be saved"))
    assert io.run({}, "", cancelled, threading.Event(), lambda _view: cancelled.set()) is None
    assert sorted(closed) == ["nx", "rk"]
