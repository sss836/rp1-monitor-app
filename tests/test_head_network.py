"""Only local fixtures. All SSH and ADB calls use deterministic stand-ins."""
from contextlib import closing
from copy import deepcopy

import pytest
from gamepad_fixtures import passing_pad
from test_interactive_head import CYCLE, ROBOT, SN, VERSIONS, _fake_tunnel, _raw

from rp1_monitor import head_network as net
from rp1_monitor import head_versions as reader
from rp1_monitor import interactive_head as head
from rp1_monitor import ledger_evidence, ledger_sync
from rp1_monitor.factory_store import FactoryStore

SUCCESS = b"4 packets transmitted, 4 received, 0% packet loss, time 3006ms\nrtt min/avg/max/mdev = 0.2/0.286/0.42/0.07 ms\n"
LOSS = b"4 packets transmitted, 3 packets received, 25% packet loss\nround-trip min/avg/max = 0.38/0.391/0.4 ms\n"
NONE = b"4 packets transmitted, 0 received, +4 errors, 100% packet loss, time 3022ms\n"


def passing():
    return {key: net.parse(key, SUCCESS) for key in net.ROUTES}


def test_six_real_directions_not_pc_pings(monkeypatch):
    _, _, tunnel = _fake_tunnel(monkeypatch)
    calls = []

    def ping(source, command):
        assert "LC_ALL=C ping -n -I " in command and " -c 4 -W 2 " in command
        assert "10.11.12.13" not in command and "sudo" not in command
        calls.append((source, command))
        return LOSS if source == "head" and " -W 2 192.168.137.250" in command else SUCCESS

    def ssh(link, command):
        assert link is tunnel
        if "dpkg-query" in command:
            return _raw("main")
        return ping("main", command)

    def adb(*args):
        if args[0] == "connect":
            return f"connected to {args[1]}\n".encode()
        source = "nx" if args[1] == reader.NX_IP + ":5555" else "head"
        assert args[:3] == ("-s", VERSIONS[source]["address"] + ":5555", "shell")
        model = VERSIONS[source]["model"].encode() + b"\0\n"
        if "dpkg-query" in args[3]:
            return model + _raw(source)
        return ping(source, args[3])

    monkeypatch.setattr(reader, "_ssh_output", ssh)
    monkeypatch.setattr(reader, "_adb", adb)
    boards, links = net.run({"robot_id": ROBOT, "tunnel": tunnel}, VERSIONS["head"]["address"])
    assert boards == VERSIONS
    assert len(calls) == len(links) == 6
    assert {(source, target) for source, target, *_ in net.ROUTES.values()} == {
        (a, b) for a in reader.NAMES for b in reader.NAMES if a != b
    }
    for src, _, a, b in net.ROUTES.values():
        assert any(source == src and f"-I {a} -c 4 -W 2 {b}" in cmd for source, cmd in calls)
    assert links["nx_head"]["source"] == "192.168.137.2"
    assert links["nx_main"]["source"] == "192.168.137.4"
    assert links["head_main"]["received"] == 3 and links["head_main"]["avg_ms"] == 0.391
    assert net.verdict(links) == "fail" and net.passed(links) == 5
    assert net.verdict(passing()) == "pass"


def test_loss_missing_data_and_bad_receipt_are_distinct():
    links = passing()
    links["main_head"] = net.parse("main_head", NONE)
    assert links["main_head"]["avg_ms"] is None
    assert net.verdict(links) == "fail"
    assert "100%" in net.describe(links["main_head"])
    links["main_head"] = net.unavailable("main_head", "没有回执")
    assert net.verdict(links) == "incomplete"
    for data in [b"", b"unauthorized", b"1 packets transmitted, 1 received", SUCCESS * 2, SUCCESS.replace(b"4 received",b"9 received")]:
        with pytest.raises(ValueError):
            net.parse("main_head", data)
    for malformed in [dict(list(links.items())[:5]), {**links, "head_main": links["head_nx"]},
                      {**links, "nx_main": {**links["nx_main"], "received": True}}]:
        with pytest.raises(ValueError):
            net.validate(malformed)


def test_missing_adb_only_marks_directions_from_that_board_unavailable(monkeypatch):
    boards = deepcopy(VERSIONS)
    boards["head"].update(versions={}, model="", error="未授权")
    monkeypatch.setattr(reader, "read", lambda *args: boards)
    monkeypatch.setattr(net, "_main", lambda ctx: {k: net.parse(k, SUCCESS) for k in ("main_nx", "main_head")})
    sent = []
    def fake(*args):
        sent.append(args[1])
        return SUCCESS
    monkeypatch.setattr(reader, "_adb", fake)
    _, links = net.run({"robot_id": ROBOT}, VERSIONS["head"]["address"])
    assert sent == [reader.NX_IP + ":5555"] * 2
    assert net.passed(links) == 4 and net.verdict(links) == "incomplete"
    assert all(links[k]["sent"] is None for k in ("head_main", "head_nx"))


def test_ssh_skips_stale_or_simulated_robot_and_attempts_both_directions(monkeypatch):
    state, _, tunnel = _fake_tunnel(monkeypatch)
    commands = []

    def output(link, command):
        commands.append(command)
        if len(commands) == 1:
            raise TimeoutError("synthetic")
        return SUCCESS

    monkeypatch.setattr(reader, "_ssh_output", output)
    state.source_kind = "simulated"
    with pytest.raises(ValueError):
        net.ping_main(tunnel, ROBOT)
    assert not commands
    state.source_kind = "ros2"
    rows = net.ping_main(tunnel, ROBOT)
    assert len(commands) == len(rows) == 2
    assert sorted(net.status(x) for x in rows.values()) == ["incomplete", "pass"]


def test_latest_links_win_on_restore_and_legacy_manual_network_is_identifiable(tmp_path):
    with closing(FactoryStore(tmp_path / "first")) as store:
        ledger_sync.ensure(store)
        store.set_model_dof(SN, 28, interactive_head=True)
        uid = head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
        head._append(store, SN, ROBOT, CYCLE, dict(capture_id=uid, changes={"network": "pass"}, note="old"))
        old = head.current(store, SN)
        assert old["checks"]["network"]["result"] == "incomplete" and "旧版" in old["checks"]["network"]["note"]
        assert any(item[3] == "通过" and item[2] == "三板互通" for item in head.details(old))
        head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS, pings=passing())
        uid = head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, passing_pad())
        head.save_results(store, SN, ROBOT, CYCLE, uid, {"quick": "pass"})
        first = ledger_evidence.items(store, SN)
        assert head.summary(head.current(store, SN)) == "通过 2/5"
        assert head.current(store, SN)["checks"]["quick"]["result"] == "incomplete"
        from test_interactive_head import passing_av
        av_id = head.save_measurement(store, SN, ROBOT, CYCLE, VERSIONS, "av", passing_av())
        head.save_results(store, SN, ROBOT, CYCLE, av_id, {"yaw": "pass", "pitch": "pass"})
        head.save_results(store, SN, ROBOT, CYCLE, av_id, {"av_observation": "pass"})
        assert head.summary(head.current(store, SN)) == "通过 5/5"
        latest = passing()
        latest["nx_main"] = net.parse("nx_main", NONE)
        newer = head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS, pings=latest)
        head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
        second = ledger_evidence.items(store, SN)
        snap = head.current(store, SN)
        assert snap["checks"]["network"]["capture_id"] == newer
        assert head.summary(snap) == "有不通过项"
        assert snap["checks"]["gamepad"]["result"] == "pass"
        page = store.export_test_report(SN, tmp_path).read_text()
        assert "实测通过 5/6" in page and "0/4" in page and "100%" in page
    with closing(FactoryStore(tmp_path / "second")) as store:
        ledger_sync.ensure(store)
        for rows in ([second, first], [first]):
            ledger_evidence.merge(store, SN, rows, {}, cid=CYCLE)
            loaded = head.current(store, SN)
            assert loaded["checks"]["network"]["result"] == "fail"
            assert loaded["checks"]["network"]["pings"] == latest
