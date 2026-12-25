"""Synthetic DH116S identity, health, frame decoding and local eligibility."""

import struct
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_dexhand import positions, replay, status

from rp1_monitor import desktop_hand_state as state
from rp1_monitor import dexhand_health as health
from rp1_monitor import dexhand_proof as proof
from rp1_monitor import dexhand_test
from rp1_monitor.dexhand_capture import Capture
from rp1_monitor.factory_store import FactoryStore


def example_device(side="left", version=122):
    words = [1 if side == "left" else 2, 11, 12, 13, 14, 15]
    return dict(
        side=side,
        model=3,
        version=version,
        words=words,
        serial=f"{words[0]:X}" + "".join(f"{n:04X}" for n in words[1:]),
    )


def qualified(sn, side="left", installation=None, version=122):
    raw = replay(side)
    device = example_device(side, version)
    raw.update(
        schema=2,
        cycle_id=sn + "#1",
        rule_version=1,
        test_id=str(uuid4()),
        installation=installation,
        device=device,
        confirmed_device=dict(device),
        signals=[[[50] * 6, [-2] * 6, [17] * 6] for _ in raw["samples"]],
        health=dict(
            complete=True,
            duration=30.0,
            attempted=300,
            delta={k: 0 for k in proof.KEYS},
            points=[[i / 10, 0.05 + i * 0.0001] for i in range(300)],
        ),
    )
    return raw


def test_hand_probe_and_health(monkeypatch):
    clock = [0.0]
    control = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(
        health,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0], sleep=lambda t: clock.__setitem__(0, clock[0] + t)
        ),
    )
    monkeypatch.setattr(health, "hand_reader", lambda bus: nullcontext(None))
    reads = iter([3, 2, 122, *example_device()["words"]])
    monkeypatch.setattr(health, "read_word", lambda *args: next(reads))
    assert health.probe_hand("can0", "left", control) == example_device()
    reads = iter([3, 2, 122, *([0] * 6)])
    with pytest.raises(ValueError):
        health.probe_hand("can0", "left", control)
    reads = iter([3, 1])
    with pytest.raises(ValueError):
        health.probe_hand("can0", "left", control)

    def read(*_):
        clock[0] += 0.001
        return 3

    monkeypatch.setattr(health, "read_word", read)
    monkeypatch.setattr(health, "link_stats", lambda _: dict.fromkeys(proof.KEYS, 0))
    log = {}
    health.health_check("can0", control, log)
    result = proof.health_view(log)
    assert result["ok"] and result["p95"] == 1 and clock[0] == pytest.approx(30)
    prev = clock[0]
    monkeypatch.setattr(
        health, "link_stats", lambda _: dict.fromkeys(proof.KEYS, int(clock[0] > prev))
    )
    with pytest.raises(ValueError, match="丢帧"):
        health.health_check("can0", control, log)
    assert not proof.health_view(log)["ok"]


def test_velocity_current_position_and_status():
    c = Capture("left")
    c.data.update(schema=2)
    positions(c, 0, [0] * 6)
    status(c, 0.01, 0)
    status(c, 0.02, 17)
    data = bytearray(64)
    data[0:2] = bytes([0x50, 6])
    for i in range(6):
        struct.pack_into("<Hhh", data, 2 + i * 6, i, -i - 1, i - 3)
    c.feed(0.03, 0x481, bytes(data), False)
    c.feed(0.04, 0x501, b"\x02\x06" + bytes(12), True)
    assert c.data["signals"] == [[[-10, -20, -30, -40, -50, -60], [-3, -2, -1, 0, 1, 2], [17] * 6]]
    assert c.data["samples"][0][2] == list(range(6))


def test_post_hardware_check_and_incomplete_communication(tmp_path):
    sn = "RP1-TEST"
    raw = qualified(sn)
    assert dexhand_test.evaluate(raw)[0] == "通过"
    for mutate in (
        lambda r: r["confirmed_device"].update(version=123),
        lambda r: r["health"]["points"].pop(),
        lambda r: r["health"]["delta"].update(bus_off=1),
        lambda r: r["signals"][3][2].__setitem__(1, 0),
    ):
        bad = deepcopy(raw)
        mutate(bad)
        assert dexhand_test.evaluate(bad)[0] != "通过"
    from contextlib import closing

    with closing(FactoryStore(tmp_path)) as store:
        store.set_model_dof(sn, 28)
        saved = store.save_dexhand(sn, "RP-1", "ros2", raw)
        assert state.read_raw(store, sn, saved) == raw
        state.remember_probe(
            store, sn, "RP-1", "left", dict(outcome="probe", device=example_device(version=123))
        )
        assert state.eligible(store, sn, saved, {})
        assert state.latest(store, sn)["left"]["verdict"] == "通过"


def test_idempotent_save_and_qt_curves(tmp_path, monkeypatch):
    from contextlib import closing

    import pyqtgraph as pg
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QWidget

    from rp1_monitor.desktop_hands import curves

    app = QApplication.instance() or QApplication([])
    host = QWidget()
    host.sn = "RP1-TEST"

    def inspect(dialog):
        choice = dialog.findChildren(QComboBox)[1]
        graph = dialog.findChild(pg.PlotWidget)
        for i, count in enumerate([12, 6, 6, 6, 1]):
            choice.setCurrentIndex(i)
            assert len(graph.listDataItems()) == count
            assert len(graph.listDataItems()[0].xData) == (300 if i == 4 else len(raw["samples"]))
        return 0

    monkeypatch.setattr(QDialog, "exec", inspect)
    with closing(FactoryStore(tmp_path)) as store:
        host.store = store
        store.set_model_dof(host.sn, 28)
        raw = qualified(host.sn)
        a = store.save_dexhand(host.sn, "RP-1", "ros2", raw)
        assert store.save_dexhand(host.sn, "RP-1", "ros2", raw) == a
        assert len(store.dexhand_history(host.sn)) == 1
        with pytest.raises(ValueError, match="不同身份或原件"):
            store.save_dexhand(host.sn, "RP-1", "ros2", dict(raw, issue="different"))
        from PySide6.QtCore import QCoreApplication, QEvent

        for _ in range(3):
            curves(host)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
            assert not host.findChildren(QDialog)
    host.close()
    app.processEvents()


def test_probe_only_and_mismatched_device_cannot_start(monkeypatch):
    from rp1_monitor import dexhand_runner as runner

    for name in ("check_idle", "link_stats"):
        monkeypatch.setattr(runner, name, lambda *_: None)
    monkeypatch.setattr(runner, "hand_bus", lambda bus: nullcontext())
    monkeypatch.setattr(runner, "probe_hand", lambda *_: example_device())
    for name in ("health_check", "run_cycle", "open_feedback"):
        monkeypatch.setattr(runner, name, lambda *_: pytest.fail("unexpected action"))
    log = []
    assert runner.run("left", None, log.append)["outcome"] == "probe"
    aborted = runner.run(
        "left", None, log.append, {"mode": "test", "serial": "other", "version": 122}
    )
    assert aborted["outcome"] == "cancelled" and "SN" in aborted["issue"]
    assert log == ["reading", "reading"]


def test_communication_timeout_and_deferred_inventory(monkeypatch):
    import threading

    from rp1_monitor import hand_inventory as native

    def timeout(*args):
        raise TimeoutError

    monkeypatch.setattr(health, "hand_reader", lambda _: nullcontext())
    monkeypatch.setattr(health, "link_stats", lambda _: dict.fromkeys(proof.KEYS, 0))
    monkeypatch.setattr(health, "read_word", timeout)
    log = {}
    with pytest.raises(TimeoutError):
        health.health_check("can0", SimpleNamespace(poll=lambda: None), log)
    view = proof.health_view(log)
    assert (view["ok"], view["attempted"], view["timeouts"], view["success_rate"]) == (
        False,
        1,
        1,
        0,
    )
    conn = SimpleNamespace(deploy_lock=threading.Lock(), tunnel=SimpleNamespace(url="dummy"))
    fleet = SimpleNamespace(
        lock=threading.Lock(),
        _closed=False,
        upgrading=set(),
        recorders={},
        legacy=SimpleNamespace(needs_work=lambda: True),
    )
    manager = SimpleNamespace(
        state_lock=threading.Lock(), _authenticated_connection=lambda *a, **k: conn, recorder=fleet
    )
    query = SimpleNamespace(robot_id="RP-1", relay_url="")
    assert native.read(manager, query) == {"deferred": True}
    assert not conn.deploy_lock.locked() and not fleet.upgrading
    fleet.legacy = None
    monkeypatch.setattr(
        native,
        "FactoryClient",
        lambda *a, **k: SimpleNamespace(
            robot_id="RP-1",
            source_kind="ros2",
            list_segments=lambda: dict(active_segment_id=None, segments=[]),
        ),
    )
    monkeypatch.setattr(native, "observe", lambda ctx, password, side, cancel, cb: side)
    assert native.read(manager, query)["hands"] == {"left": "left", "right": "right"}
    assert not conn.deploy_lock.locked() and not fleet.upgrading


def test_observed_identity_compares_with_selected_event_not_stale_station():
    current = qualified("RP-1", version=123)
    text = proof.description(current, "a" * 64)
    right = proof.description(qualified("RP-1", "right"), "b" * 64)
    events = []
    states = {}
    for key, value in [
        ("SYS-013", text + "\n" + right),
        ("SYS-013/left", text),
        ("SYS-013/right", right),
    ]:
        states[key] = dict(verdict="通过", head="new" + key)
        for head, details in (("new", value), ("old", value.replace("1.23", "1.22"))):
            events.append(
                dict(
                    row_key=key,
                    event_id=head + key,
                    summary=dict(entry=dict(row={"actual_result": details})),
                )
            )
    assert not proof.stale_hands({}, states, events, seen={"left": current["device"]})
    assert proof.stale_hands({}, states, events, seen={"left": example_device()})[0].startswith(
        "左手实物"
    )


def test_native_hand_policy_route_and_guard(tmp_path, monkeypatch):
    from contextlib import closing

    from rp1_monitor.ledger_sync import BASE
    from rp1_monitor.local_records import domain_guard
    from rp1_monitor.platform_workspace import NativePlatformService

    calls = []

    def call(method, path, **params):
        calls.append((method, path, params))
        return dict(rules={}, installations={})

    native = NativePlatformService(tmp_path / "state", factory_directory=tmp_path / "data")
    monkeypatch.setattr(native, "_require", lambda: None)
    monkeypatch.setattr(native, "session", lambda: dict(system="MFG"))
    native.client = SimpleNamespace(call=call)
    sn = "RP-1"
    with closing(native._records_store()) as store:
        store.set_model_dof(sn, 28)
        with domain_guard(store, sn), pytest.raises(ValueError, match="提交"):
            native._operation("ledger_hand_policy", dict(sn=sn))
        assert not calls
        native._operation("ledger_hand_policy", dict(sn=sn))
        record = dict(id=str(uuid4()))
        native._operation("ledger_hand_installations", dict(sn=sn, record=record))
        assert calls == [
            ("GET", BASE + sn + "/hands", {}),
            ("POST", BASE + sn + "/hands/installations", dict(payload=record, key=record["id"])),
        ]
        assert state.policy_for(store, sn) == dict(rules={}, installations={})


def test_automatic_inventory_and_replacement(tmp_path, monkeypatch):
    from contextlib import closing

    from PySide6.QtWidgets import QApplication, QInputDialog, QLabel, QMessageBox, QWidget

    from rp1_monitor import desktop_hands, dexhand_transport, ledger_sync

    app = QApplication.instance() or QApplication([])
    host = QWidget()
    ctx = dict(connected=True, robot_id="RP-1", tunnel=object())
    host.sn = "RP1-TEST"
    host.busy = host.closing = host.closed = False
    host.result_summary = SimpleNamespace(busy=False)
    host.model = SimpleNamespace(currentData=lambda: 28)
    host._motion_active_id = None
    host._image_link = lambda: True
    host.motor_maintenance_context = lambda: ctx
    host.notice = QLabel()
    host.hand_phase = SimpleNamespace(emit=lambda *_: None)
    host.refresh_local = lambda: None
    devices = {s: example_device(s) for s in state.SIDES}
    actions, confirmations = [], []

    def job(work, done, after_success=None, **_):
        done(work())
        if after_success:
            after_success()

    def observe(ctx, password, side, cancel, progress, device=None):
        if device is None:
            return dict(outcome="probe", device=devices[side])
        actions.append(side)
        raw = qualified(host.sn, side)
        raw.update(
            device=device,
            confirmed_device=device,
            started_at=f"2026-12-25T10:0{len(actions)}:00+00:00",
            ended_at=f"2026-12-25T10:0{len(actions)}:43+00:00",
        )
        return raw

    def confirm(parent, title, *args):
        confirmations.append(title)
        return QMessageBox.StandardButton.Yes

    host._job = job
    monkeypatch.setattr(QInputDialog, "getText", lambda *a: pytest.fail("manual SN prompt"))
    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(a[2]))
    monkeypatch.setattr(dexhand_transport, "observe", observe)
    with closing(FactoryStore(tmp_path)) as store:
        host.store = store
        store.set_model_dof(host.sn, 28)
        ledger_sync.ensure(store)
        desktop_hands.start(host, "pending")
        before = state.latest(store, host.sn)
        assert actions == ["left", "right"]
        assert all(r["verdict"] == "通过" for r in before.values())
        old = devices["left"]["serial"]
        ticket = dict(serial=old, id=str(uuid4()), version=122, hardware="H6E001")
        policy = dict(rules={}, installations=dict(left=ticket))
        state.cache_policy(store, host.sn, policy)
        devices["left"] = dict(
            devices["left"], serial="3" + old[1:], words=[3, *devices["left"]["words"][1:]]
        )
        desktop_hands.start(host, "probe")
        assert len(actions) == 2
        desktop_hands.start(host, "pending")
        desktop_hands.start(host, "pending")
        assert actions == ["left", "right", "left"]
        assert confirmations == ["确认空载动作测试"] * 2
        after = state.latest(store, host.sn)
        assert after["right"] == before["right"]
        assert len(store.dexhand_history(host.sn)) == 3
        raw = state.read_raw(store, host.sn, after["left"])
        assert raw["previous_serial"] == old and raw["installation"] is None
        assert raw["observed_after"] == ticket["id"]
        assert not proof.check_summary(policy, "left", after["left"]["reason"])
        ticket["id"] = str(uuid4())
        assert proof.check_summary(policy, "left", after["left"]["reason"])
        devices["right"] = dict(devices["left"], side="right")
        desktop_hands.start(host, "pending")
        assert "SN 相同" in host.notice.text() and len(actions) == 3
    host.close()
    app.processEvents()
