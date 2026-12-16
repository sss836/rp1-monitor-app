"""Synthetic RP deployment and feedback only. Never open CAN, SSH or a real motor."""

import io
import json
import math
import shlex
import socket
import struct
import time
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from rp1_monitor import calibration, postzero, postzero_passive, rp24
from rp1_monitor import calibration_mapping as cm
from rp1_monitor import joint_angle_monitor as monitor
from rp1_monitor import motor_firmware_remote as fw
from rp1_monitor import motor_parameters_remote as params
from rp1_monitor import postzero_reader as reader
from rp1_monitor import postzero_transport as transport
from rp1_monitor import rp24_zero as zero
from rp1_monitor.factory_result_summary import _zero_reference_summary
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.zero_reference_check import ZeroReferenceCheck


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "ROOT", str(tmp_path))
    monkeypatch.setattr(params, "ROOT", tmp_path)
    motors = dict(
        motor_type="RP",
        motor_id=list(range(1, 8)) * 2 + list(range(1, 6)) * 2,
        motor_interface=["can3", "can2", "can0", "can1"],
        motor_num=[7, 7, 5, 5],
        motor_interface_type=["canfd"] * 4,
        master_id_offset=16,
        motor_model=[0, 1, 2] * 8,
        motor_zero_offset=[0.0] * 4 + [0.488, -0.763] + [0.0] * 5 + [-0.7696, 0.4932] + [0.0] * 11,
    )
    motors["motor_zero_offset"][7] = 0.12
    config = dict(
        motors=motors,
        robot=dict(
            motor_sign=[1] * 7 + [-1] + [1] * 16,
            close_chain_motor_idx=[4, 5, 11, 12],
            urdf2motor=list(rp24.ORDER),
        ),
    )
    for rel, data in [(rp24.ROBOT, config), (rp24.ZERO, dict(motors, motor_type=["RP"] * 4))]:
        f = tmp_path / rel
        f.parent.mkdir(parents=True)
        f.write_bytes(yaml.safe_dump(data).replace("\n", "\r\n").encode())
    return tmp_path


def payload(*, angle=2, fault=0, speed=-22):
    return b"\x06\x00\x00" + struct.pack(">Hiihhh", fault, angle, speed, -238, 4112, 3050) + b"\x00"


def response(raw, *, cid=0x411, timestamp=55):
    packet = reader.FRAME.pack(cid, len(raw), 1, 0, 0, raw)
    stamps = [(socket.SOL_SOCKET, reader.SO_TIMESTAMPNS, reader.TIMESPEC.pack(2, timestamp))]
    return reader.decode_response(
        packet,
        stamps,
        0,
        motor_id=1,
        rp=True,
        sent_realtime_ns=2000000040,
        sent_monotonic_ns=40,
        now_realtime_ns=2000000060,
        now_monotonic_ns=60,
    )


def test_rp_current_packet():
    command = reader.FRAME.unpack(reader.position_query(1, rp=True))
    assert command[:3] == (0x501, 1, 1) and command[5] == b"\x01" + bytes(63)
    assert reader.reply_id(7, True) == 0x417
    received = response(payload(angle=-1234))
    assert received["status"] == "fresh" and received["angle_deg"] == pytest.approx(
        math.degrees(-0.1234)
    )
    assert received["rx_monotonic_ns"] == 55
    assert rp24.decode(payload()) == pytest.approx(
        dict(
            angle_deg=math.degrees(0.0002),
            fault=0,
            speed_rad_s=-0.0022,
            current_a=-2.38,
            motor_c=41.12,
            mos_c=30.50,
        )
    )
    assert response(payload(), cid=0x412)["status"] == "invalid"
    assert response(payload(), timestamp=40)["status"] == "invalid"
    assert response(payload()[:12])["status"] == "invalid"
    assert response(b"\xa0\x01" + bytes(18))["status"] == "invalid"
    failed = response(payload(fault=0x8101))
    assert (
        failed["fault"] == 0x8101 and failed["status"] == "invalid" and failed["angle_deg"] is None
    )
    assert "8101" in postzero._sample_diagnostics(failed, rp=True)[0][1]


@pytest.mark.parametrize(
    "field,bad",
    [
        ("motor_num", [7, 7, 7, 7]),
        ("motor_id", [1] * 24),
        ("motor_type", ["RP", "RP", "RP", "LRO"]),
        ("motor_type", None),
        ("motor_model", [3] * 24),
        ("motor_model", [True] * 24),
        ("motor_zero_offset", [float("nan")] * 24),
        ("motor_interface", ["can0"] * 4),
        ("motor_interface_type", "can"),
        ("master_id_offset", True),
    ],
)
def test_invalid_binding_rejected(deploy, field, bad):
    path = deploy / rp24.ROBOT
    config = yaml.safe_load(path.read_bytes())
    config["motors"][field] = bad
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError):
        rp24.load(deploy, 24)


def test_match_both_configs_and_protocol_protection(deploy):
    p = rp24.load(deploy, 24, for_zero=True)
    assert rp24.entries(p)[0]["interface"] == "can3"
    with pytest.raises(ValueError, match="RP"):
        reader.load_configuration(24)
    with pytest.raises(ValueError, match="RP"):
        params.configuration(24)
    with pytest.raises(ValueError, match="RP"):
        fw.configuration(24, deploy)
    installed = deploy / rp24.INSTALLED
    installed.parent.mkdir(parents=True)
    installed.symlink_to(deploy / rp24.ROBOT)
    assert rp24.load(deploy, 24) == p
    path = deploy / rp24.ZERO
    data = yaml.safe_load(path.read_bytes())
    data["motor_model"][1] = 0
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="不一致"):
        rp24.load(deploy, 24, for_zero=True)
    installed.unlink()
    installed.write_text(yaml.safe_dump({"motors": data, "robot": {}}))
    with pytest.raises(ValueError, match="不一致"):
        rp24.load(deploy, 24)
    wrong = deploy / rp24.ROBOT.replace("rp1_24dof", "rp1")
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes((deploy / rp24.ROBOT).read_bytes())
    with pytest.raises(ValueError, match="24"):
        rp24.load(deploy, 28)


@pytest.mark.parametrize("mode", ["passive", "query"])
def test_read_session_and_replay(deploy, monkeypatch, mode):
    sid = str(uuid4())
    samples = []

    def check():
        if len(samples) >= 24:
            raise reader.Cancelled()

    control = SimpleNamespace(check=check, pause=lambda _: check())
    monkeypatch.setattr(reader, "SessionControl", lambda *args: control)
    monkeypatch.setattr(postzero_passive, "PassiveControl", lambda *args: control)
    monkeypatch.setattr(reader, "MOTOR_CONTROL_LOCK", str(deploy / "testlock"))
    monkeypatch.setattr(
        reader, "WriterGuard", lambda _: SimpleNamespace(check=lambda **kw: check())
    )
    monkeypatch.setattr(reader, "restrict_affinity", lambda: [2])
    opened = {}

    def fake_open(interface, ids):
        opened[interface] = ids
        return SimpleNamespace(close=lambda: None, setsockopt=lambda *a: None)

    monkeypatch.setattr(reader, "open_can", fake_open)

    def query(sock, motor, ctl, guard, *, rp):
        assert rp
        item = response(payload())
        item.update(
            query_sent_monotonic_ns=time.monotonic_ns(), rx_monotonic_ns=time.monotonic_ns() + 1
        )
        samples.append(item)
        return item

    def listen(sockets, motors, ctl, previous_rx, *, rp):
        start = time.monotonic_ns()
        for _ in motors:
            item = query(None, 1, ctl, None, rp=rp)
            del item["query_sent_monotonic_ns"]
            item["enabled"] = None
        return start, samples

    monkeypatch.setattr(reader, "query_once", query)
    monkeypatch.setattr(postzero_passive, "collect_round", listen)
    remote = postzero_passive if mode == "passive" else reader
    output = io.StringIO()
    status = remote.run_session(24, sid, live=True, stdin=io.StringIO(), output=output)
    assert status == 0, output.getvalue()[-350:]
    session = postzero.LiveMotorAngles(sid, 24, "TEST", capture_mode=mode)
    events = [json.loads(line) for line in output.getvalue().splitlines()]
    for event in events:
        session.ingest(event)
    assert opened["can3"] == list(range(0x411, 0x418))
    row = session.report()["rows"][0]
    assert row["model_name"] == "RP_6562" and row["motor_c"] == pytest.approx(41.12)
    broken = deepcopy(events[0])
    broken["rp_profile"]["motor_id"][0] = 0
    with pytest.raises(ValueError):
        postzero.validate_metadata(broken)
    replay = postzero.LiveMotorAngles(sid, 24, "TEST", capture_mode=mode)
    replay.ingest(events[0])
    with pytest.raises(ValueError):
        replay.ingest(dict(events[1], angle_deg=9))


def test_rp_logical_position_and_archive(deploy):
    motors, digest, binding = monitor._read_binding(24)
    profile = binding["rp_profile"]
    assert motors[0]["interface"] == "can3"
    assert cm.encoder_joint_angle(binding, "right_hip_pitch_joint", {7: 0}) == pytest.approx(-0.12)
    with pytest.raises(ValueError):
        cm.logical_to_motor([0] * 24, binding)
    events = transport._JointMonitorEvents(sid := str(uuid4()), 24)

    def read(kind, **kwargs):
        return events.read(json.dumps(dict(type=kind, session_id=sid, **kwargs)).encode())

    read(
        "metadata",
        dof=24,
        joint_names=binding["joint_names"],
        configuration_sha256=digest,
        rp_profile=profile,
    )
    check = ZeroReferenceCheck(24, digest, rp_profile=profile)
    check.arm()
    for seq in range(1, 5):
        start = seq * 10**9
        samples = {
            i: dict(angle_deg=0.0, rx_monotonic_ns=start + (i + 1) * 30_000_000) for i in range(24)
        }
        degrees, stamps = monitor._logical_positions(binding, samples, {})
        assert all(v is not None for v in degrees)
        check.feed(
            read(
                "frame",
                sequence=seq,
                frame_monotonic_ns=start + 900_000_000,
                sweep_s=0.9,
                positions_deg=degrees,
                rx_monotonic_ns=stamps,
                raw_angles_deg=[0.0] * 24,
                raw_rx_monotonic_ns=[v["rx_monotonic_ns"] for v in samples.values()],
                raw_received_at=["2026-12-15T00:00:00.000000001Z"] * 24,
            )
        )
    del samples[4]
    degrees, _ = monitor._logical_positions(binding, samples, {})
    assert degrees.count(None) == 2
    report = check.report()
    assert report["results"][0]["status"] == "passed"
    data = dict(
        kind="zero_reference_check",
        sn="TEST-24",
        robot_id="TEST",
        dof=24,
        preview_source="ros2",
        stream_id=str(uuid4()),
        run_id=str(uuid4()),
        configuration_sha256=digest,
        report=report,
        saved_at="2026-12-15T00:01:00+00:00",
        end_reason="离线回放",
    )
    with closing(FactoryStore(deploy / "factory")) as store:
        store.save_zero_reference_check("TEST-24", data, "TEST")
        saved = store.zero_reference_check("TEST-24")
        assert saved["report"] == report
        assert digest[:12] in _zero_reference_summary(saved)
        data["run_id"] = str(uuid4())
        report["source"]["rp_profile"]["motor_sign"][0] = -1
        with pytest.raises(ValueError):
            store.save_zero_reference_check("TEST-24", data, "TEST")


def test_remote_sources_and_binding(tmp_path):
    known = tmp_path / "known_hosts"
    known.touch()
    argv = calibration.calibration_ssh_arguments("robo@192.0.2.7", known, robot_id="TEST", rp=True)
    assert "-tt" in argv and "-oStrictHostKeyChecking=yes" in argv
    assert len(argv[-1].encode()) < 131072
    source = shlex.split(argv[-1])[-1]
    assert "rp24_zero" in source and "execv(" not in source
    compile(source, "rp-check", "exec")
    with pytest.raises(ValueError):
        calibration.remote_calibration_script("TEST", 28, rp=True)
    for mode in ["query", "passive", "joint_monitor"]:
        source = transport.helper_source(mode)
        assert "rp24_zero" not in source
        compile(source, mode, "exec")
        assert len(transport.build_remote_command(source, 24, str(uuid4())).encode()) < 131072


def test_rp_driver_and_identity_preflight(deploy, monkeypatch):
    import hashlib

    pointer = deploy / "installation.json"
    pointer.write_text(json.dumps(dict(robot_id="R", release="a" * 32)))
    sources = deploy / "src/motors/src/drivers/rp"
    sources.mkdir(parents=True)
    for ext in ("cpp", "hpp"):
        (sources / ("rp_motor_driver." + ext)).write_bytes((ext + "\r\n").encode())
    with pytest.raises(ValueError, match="版本"):
        zero.preflight(deploy, deploy, "R")
    monkeypatch.setattr(
        zero,
        "DRIVER_PAIRS",
        {tuple(hashlib.sha256((ext + "\n").encode()).hexdigest() for ext in ("cpp", "hpp"))},
    )
    assert zero.preflight(deploy, deploy, "R")[0] == rp24.load(deploy, 24)
    with pytest.raises(ValueError, match="身份"):
        zero.preflight(deploy, deploy, "wrong")
    assert zero.conflict("/bin/cansend", ["cansend"])


@pytest.mark.parametrize(
    "failure,writes",
    [
        ("none", 1),
        ("moving", 0),
        ("jump", 0),
        ("fault", 0),
        ("timeout", 0),
        ("changed", 0),
        ("stale", 0),
        ("after", 1),
        ("short", 1),
        ("moved", 0),
        ("after_timeout", 1),
    ],
)
def test_zero_is_single_and_fail_closed(monkeypatch, failure, writes):
    packets = []
    events = []

    def send(packet):
        packets.append(packet)
        return len(packet) - int(failure == "short")

    def query(conn, motor, ctl, guard, *, rp):
        assert motor == 3 and rp
        if failure == "timeout" or failure == "after_timeout" and packets:
            return dict(status="timeout")
        angle = 2300 if not packets or failure == "after" else 0
        if failure == "jump" and events:
            angle += 100
        events.append("query")
        return dict(
            status="fresh",
            rx_monotonic_ns=time.monotonic_ns() - (10**9 if failure == "stale" else 0),
            raw_hex=payload(
                angle=angle, speed=500 if failure == "moving" else 0, fault=int(failure == "fault")
            ).hex(),
        )

    def recheck():
        if failure == "changed":
            raise ValueError("changed")

    guard = SimpleNamespace(check=lambda **kw: None, control=SimpleNamespace(pause=lambda _: None))
    monkeypatch.setattr(reader, "query_once", query)

    def invoke():
        return zero._write_once(
            SimpleNamespace(send=send),
            {"motor_id": 3},
            guard,
            recheck,
            lambda event, angle: events.append(event),
            0 if failure == "moved" else math.degrees(0.23),
        )

    if failure == "none":
        assert invoke() == 0 and events[-1] == "readback_only"
    else:
        with pytest.raises(ValueError):
            invoke()
    assert len(packets) == writes
    if writes:
        assert reader.FRAME.unpack(packets[0]) == (0x383, 5, 1, 0, 0, b"\x01" + bytes(63))
        assert events[2] == "intent"
        if failure != "none":
            assert events[-1] == "indeterminate"


def test_native_dialog_resets_acknowledgements(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.desktop_joints import CalibrationDialog

    app = QApplication.instance() or QApplication([])
    hosts = tmp_path / "known_hosts"
    hosts.touch()
    ctx = dict(robot_id="TEST", connected=True, known_hosts=hosts, target="robo@192.0.2.1")
    status = dict(
        robot_id="TEST",
        source_kind="ros2",
        stream_id="mock",
        can_preflight=True,
        configuration_binding="test",
        configured_dof=None,
        health_dof=None,
    )
    dialog = CalibrationDialog(None, lambda: ctx, lambda: status)
    try:
        dialog.calibration_dof.setCurrentIndex(dialog.calibration_dof.findData(24))
        for box in dialog.acknowledgements:
            box.setChecked(True)
        dialog.motor_family.setCurrentIndex(1)
        assert not dialog.rp_note.isHidden()
        assert all(not c.isChecked() for c in dialog.acknowledgements)
        assert not dialog.launch.isEnabled()
        dialog.calibration_dof.setCurrentIndex(dialog.calibration_dof.findData(28))
        assert not dialog.motor_family.isEnabled() and dialog.motor_family.currentData() == "lro"
    finally:
        dialog.close()
        app.processEvents()


def test_native_rp_link_and_freshness():
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.app_shell import AppMonitorWindow
    from rp1_monitor.desktop_joints import JointInspectionPanel
    from rp1_monitor.desktop_motor_maintenance import MotorMaintenancePanel

    app = QApplication.instance() or QApplication([])
    joints = JointInspectionPanel()
    maintenance = MotorMaintenancePanel()
    pages = []
    links = SimpleNamespace(
        joint_inspection_panel=joints,
        motor_maintenance_panel=maintenance,
        refresh_motor_maintenance=lambda: None,
        navigate=pages.append,
    )
    maintenance.configure(
        dict(target="robo@192.0.2.1", robot_id="TEST"), "SYNTHETIC-SN", 24, lambda *args: None
    )
    maintenance.rp_observation_requested.connect(
        lambda: AppMonitorWindow.open_rp_observation(links)
    )
    try:
        maintenance.password.setText("sample")
        maintenance.rp_observe.click()
        assert pages == [8] and not maintenance.password.text()
        dialog = joints.postzero_dialog
        assert (
            dialog.worker is None
            and dialog.dof.currentData() == 24
            and dialog.mode.currentData() == "passive"
        )
        row = dict(
            index=0,
            interface="can3",
            motor_id=1,
            model_name="RP_6562",
            age_s=0.05,
            status="fresh",
            sample=dict(enabled=None),
            **rp24.decode(payload()),
        )
        dialog.session = SimpleNamespace(dof=24, report=lambda: dict(rows=[row], dof=24))
        dialog.render_live()
        values = [dialog.table.item(0, i).text() for i in range(10)]
        assert "RP_6562" in values[0] and values[5:] == [
            "未知",
            "41.12",
            "30.50",
            "-2.38",
            "-0.0022",
        ]
        row.update(status="stale")
        dialog.render_live()
        assert all(dialog.table.item(0, i).text() == "—" for i in [1, 6, 7, 8, 9])
        row.update(status="invalid", sample=dict(fault=0x9123, kernel_rx_timestamp=True))
        dialog.render_live()
        assert "0x9123" in dialog.table.item(0, 4).text()
        dialog.session = None
    finally:
        maintenance.close()
        joints.close()
        app.processEvents()


def test_raw_passive_can_input_has_no_transmission(deploy):
    class FakeSocket:
        queue = False

        def recvmsg(self, *_args):
            if not self.queue:
                raise BlockingIOError
            data = reader.FRAME.pack(0x411, 20, 1, 0, 0, payload())
            stamp = reader.TIMESPEC.pack(*divmod(time.time_ns(), 10**9))
            return data, [(socket.SOL_SOCKET, reader.SO_TIMESTAMPNS, stamp)], 0, None

    sock = FakeSocket()

    def wait(*args):
        sock.queue = True
        return [sock]

    motor = rp24.entries(rp24.load(deploy, 24))[0]
    start, items = postzero_passive.collect_round(
        {"can3": sock}, [motor], SimpleNamespace(check=lambda: None, wait=wait), {}, rp=True
    )
    assert items[0]["status"] == "fresh" and items[0]["enabled"] is None
    assert items[0]["rx_monotonic_ns"] >= start and items[0]["raw_hex"] == payload().hex()


def test_recheck_real_files_not_same_mtime_cache(deploy):
    import os

    p = rp24.load(deploy, 24)
    p["motor_model"][0] = 1
    assert rp24.load(deploy, 24)["motor_model"][0] == 0
    source = deploy / rp24.ROBOT
    times = source.stat()
    data = source.read_bytes()
    alt = data.replace(b"motor_type: RP", b"motor_type: XX")
    assert alt != data and len(alt) == len(data)
    source.write_bytes(alt)
    os.utime(source, ns=(times.st_atime_ns, times.st_mtime_ns))
    with pytest.raises(ValueError):
        reader.observation(24)
