"""Isolated fixtures and fake transports only. No hardware, station or platform access."""
import csv
import io
import json
import subprocess
from contextlib import closing, nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from gamepad_fixtures import failing_pad, passing_pad, quick_pad
from test_merge_controller import lab as lab

from rp1_monitor import head_gamepad_io as pad_io
from rp1_monitor import head_network as net
from rp1_monitor import head_versions as reader
from rp1_monitor import interactive_head as head
from rp1_monitor import ledger_evidence, ledger_sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.factory_test_catalog import test_catalog as cases

SN = "SYNTH-HEAD"
CYCLE = SN + "#1"
ROBOT = "FIXTURE"
VERSIONS = {
    "main": {"address": "SSH", "model": "", "error": "",
             "versions": {"robopi-addon": "1.8.28-2", "roboparty-rp-server": "1.7.5-1", "roboparty-bms": "1.6.9-1"}},
    "nx": {"address": reader.NX_IP, "model": "NVIDIA Jetson Orin NX", "error": "",
           "versions": {"roboparty-nvi": "39.2.1-4", "nvidia-l4t-core": "39.2.1-20260806224157"}},
    "head": {"address": "10.11.12.13", "model": "Orange Pi Zero 3W", "error": "",
             "versions": {"roboparty-headapp": "0.4.47", "roboparty-rp-head": "0.2.9-1"}},
}


def passing_av():
    return {"exit_code": 0, "issue": "", "incident": "", "lines": [
        "[quick] ✅ 屏幕: 7 种图案播放完成（请目视确认）",
        "[quick] ✅ 摄像头: 预览完成 640x480（请目视确认）",
        "[quick] ✅ 扬声器: 测试语音播放完成（请听声确认）",
        "[quick] ✅ 麦克风: 录音+回放完成 3.0s rms=579.4（请听声确认）",
        "[quick] 完成: 4 项 / 4 通过 / 0 失败 / 0 跳过",
    ]}


def _passing_links():
    return {key: net.parse(key, b"4 packets transmitted, 4 received, 0% packet loss") for key in net.ROUTES}


@pytest.fixture
def store(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as result:
        result.set_model_dof(SN, 28, interactive_head=True)
        yield result


def test_variant_is_orthogonal_to_actuator_count_and_old_records(store, tmp_path):
    store.set_model_dof("OTHER", 28)
    store.set_model_dof("LEGACY", 24)
    assert store.model_label(SN) == "28轴＋交互头"
    assert store.model_label("OTHER") == "28轴"
    assert store.model_label("LEGACY") == "24轴"
    with pytest.raises(ValueError):
        store.set_model_dof("LEGACY", 24, interactive_head=True)
    assert not store.has_interactive_head("LEGACY")
    store.set_model_dof(SN, 28)
    assert store.has_interactive_head(SN)
    assert cases(24, interactive_head=True) == cases(24)
    assert cases(28, interactive_head=True)[:-1] == cases(28)
    assert cases(28, interactive_head=True)[-1]["code"] == "SYS-016"
    assert ledger_sync.catalog(store, SN) == ledger_sync.catalog(store, "OTHER")
    assert ledger_sync.model_of(store, SN) == "28轴"
    with closing(FactoryStore(tmp_path / "factory")) as second:
        assert second.has_interactive_head(SN)
        assert not second.has_interactive_head("OTHER")
    with closing(FactoryStore(tmp_path / "free", free_test=True)) as free:
        with pytest.raises(ValueError):
            free.set_model_dof(SN, 28, interactive_head=True)


def test_cycle_and_binding_guards(store):
    ledger_sync.ensure(store)
    store.set_model_dof("BARE", 28)
    with pytest.raises(ValueError, match="交互头"):
        head.save_versions(store, "BARE", ROBOT, "BARE#1", VERSIONS)
    store.db.execute("INSERT INTO manual_sample_origin VALUES(?,?,?)", (SN, ROBOT, "simulated"))
    store.db.commit()
    with pytest.raises(ValueError, match="不匹配"):
        head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    store.db.execute("DELETE FROM manual_sample_origin")
    store.db.commit()
    uid = head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    assert store.report_identity(SN) == store.sn_identity(SN) == {"robot_id": ROBOT, "source_kind": "ros2"}
    with pytest.raises(ValueError):
        store._check_identity(SN, ROBOT, "simulated")
    with pytest.raises(ValueError):
        head.save_versions(store, SN, "OTHER", CYCLE, VERSIONS)
    with pytest.raises(ValueError, match="保留"):
        store.set_model_dof(SN, 28, interactive_head=False)
    with pytest.raises(ValueError, match="保留"):
        store.set_model_dof(SN, 24)
    assert store.model_label(SN) == "28轴＋交互头"
    ledger_sync.remember_cycle(store, SN, CYCLE, "CLOSED")
    with pytest.raises(ValueError, match="关闭"):
        head.save_results(store, SN, ROBOT, CYCLE, uid, {"quick": "pass"})
    ledger_sync.remember_cycle(store, SN, SN + "#2", "OPEN")
    assert not head.current(store, SN)["history"]
    with pytest.raises(ValueError, match="切换"):
        head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    with pytest.raises(ValueError, match="版本"):
        head.save_results(store, SN, ROBOT, SN + "#2", uid, {"quick": "pass"})


def test_saved_notes_are_readable_after_redaction(store):
    uid = head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    with pytest.raises(ValueError, match="500"):
        head.save_results(store, SN, ROBOT, CYCLE, uid, {"yaw": "pass"}, "X" * 492 + " token=x")
    assert len(head.current(store, SN)["history"]) == 1
    head.save_results(store, SN, ROBOT, CYCLE, uid, {"yaw": "pass"}, "token=x")
    assert head.current(store, SN)["checks"]["yaw"]["note"] == "token=***"


def test_latest_actual_test_wins_without_copying_a_prior_capture(store, tmp_path):
    uid = head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS, pings=_passing_links())
    assert set(head.current(store, SN)["checks"]) == {"network"}
    for invalid in ({}, {"gamepad": "pass"}, {"gamepad": "av_only"}, {"quick": "skip"}, {"fake": "pass"}, {"network": "pass"}):
        with pytest.raises(ValueError):
            head.save_results(store, SN, ROBOT, CYCLE, uid, invalid)
    pass_id = head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, passing_pad())
    head.save_results(store, SN, ROBOT, CYCLE, pass_id, {"quick": "av_only"}, "=bad <b>key</b>")
    assert head.summary(head.current(store, SN)) == "通过 2/5"
    fail_id = head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, failing_pad())
    snap = head.current(store, SN)
    assert snap["checks"]["gamepad"]["result"] == "fail"
    assert snap["checks"]["network"]["result"] == "pass"
    assert head.summary(snap) == "有不通过项"
    page = store.export_test_report(SN, tmp_path).read_text()
    for text in ("28轴＋交互头", "SYS-016", "有不通过项", "音视频通过，双轴待测", "1.8.28-2", "39.2.1-4",
                 "0.4.47", "roboparty-bms</td><td>1.6.9-1", "&lt;b&gt;key&lt;/b&gt;"):
        assert text in page
    assert "<b>key</b>" not in page
    assert all(net.direction(key) in page for key in net.ROUTES) and "实测通过 6/6" in page
    with head.export_csv(snap, tmp_path).open(encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    assert any(r["备注或来源"].startswith("'=bad") for r in rows)
    assert "串到 B" in page and "buttons[0]" in page and "axes[5]" in page
    assert any(r["项目"] == "A" and r["实测结果"] == "串到 B" for r in rows)
    assert [r["实测结果"] for r in rows if r["项目"] == "手柄映射"] == ["不通过", "通过"]
    assert {r["版本记录 ID"] for r in rows} == {uid, pass_id, fail_id}
    assert sum("4/4" in r["实测结果"] for r in rows) == 6
    partial = deepcopy(VERSIONS)
    partial["head"].update(model="", versions={}, error="连接超时")
    head.save_versions(store, SN, ROBOT, CYCLE, partial)
    latest = head.current(store, SN)
    assert latest["checks"] == {}
    assert latest["capture"]["boards"]["head"]["versions"] == {}
    assert "版本未读全" in head.summary(latest)
    assert len(latest["history"]) == 5
    with pytest.raises(ValueError, match="版本已更新"):
        head.save_results(store, SN, ROBOT, CYCLE, uid, {"quick": "pass"})
    with closing(FactoryStore(tmp_path / "factory")) as reopened:
        assert latest == head.current(reopened, SN)


def test_evidence_restores_originals_without_reversing_retests_or_requiring_new_tables(store, tmp_path):
    ledger_sync.ensure(store)
    uid = head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, passing_pad())
    head.save_results(store, SN, ROBOT, CYCLE, uid, {"quick": "pass"})
    earlier = ledger_evidence.items(store, SN)
    head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, failing_pad())
    final = ledger_evidence.items(store, SN)
    with closing(FactoryStore(tmp_path / "new")) as other:
        ledger_sync.ensure(other)
        ledger_evidence.merge(other, SN, [final, earlier], {}, cid=CYCLE)
        ledger_evidence.merge(other, SN, [earlier], {}, cid=CYCLE)
        assert other.model_label(SN) == "28轴＋交互头"
        snap = head.current(other, SN)
        assert snap["checks"]["gamepad"]["result"] == "fail" and len(snap["history"]) == 3
    old = dict(earlier)
    del old["interactive_head_records"], old["sn_interactive_heads"]
    with closing(FactoryStore(tmp_path / "old")) as other:
        ledger_sync.ensure(other)
        ledger_evidence.merge(other, SN, [old], {}, cid=CYCLE)
        assert other.model_label(SN) == "28轴"
        assert "SYS-016" not in other.export_test_report(SN, tmp_path).read_text()
    broken = deepcopy(final)
    broken["interactive_head_records"] = [r for r in broken["interactive_head_records"] if r["id"] != uid]
    with closing(FactoryStore(tmp_path / "broken")) as other:
        ledger_sync.ensure(other)
        with pytest.raises(ValueError, match="同机"):
            ledger_evidence.merge(other, SN, [broken], {}, cid=CYCLE)
        assert not other.has_interactive_head(SN) and not head.current(other, SN)["history"]


def _raw(board):
    return "".join(f"{k}\tinstalled\t{v}\n" for k, v in VERSIONS[board]["versions"].items()).encode()


def _fake_tunnel(monkeypatch):
    state = SimpleNamespace(robot_id=ROBOT, source_kind="ros2")
    monkeypatch.setattr(reader.FactoryClient, "probe", lambda _self: vars(state))
    commands = []

    class Channel:
        def exec_command(self, command):
            commands.append(command)

        def makefile(self, mode):
            return io.BytesIO(_raw("main"))

        def recv_exit_status(self):
            return 0

        def close(self):
            commands.append("closed")

        def settimeout(self, seconds):
            assert seconds > 0

        def shutdown_write(self):
            pass

    tunnel = SimpleNamespace(url="http://127.0.0.1:9305", transport=SimpleNamespace(open_session=lambda timeout: Channel()))
    return state, commands, tunnel


def test_inventory_only_uses_the_pinned_device_and_installed_package_status(monkeypatch):
    state, commands, tunnel = _fake_tunnel(monkeypatch)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        assert kwargs["timeout"] < 10 and not kwargs.get("shell")
        if args[1] == "connect":
            return SimpleNamespace(returncode=0, stdout=f"already connected to {args[2]}\n".encode())
        assert args[1] == "-s" and args[3] == "shell"
        board = "nx" if args[2] == reader.NX_IP + ":5555" else "head"
        assert args[2] == VERSIONS[board]["address"] + ":5555"
        assert all(name in args[4] for name in reader.PACKAGES[board])
        raw = VERSIONS[board]["model"].encode() + b"\0\n" + _raw(board)
        return SimpleNamespace(returncode=0, stdout=raw)
    monkeypatch.setattr(subprocess, "run", run)
    ctx = {"tunnel": tunnel, "robot_id": ROBOT}
    assert reader.read(ctx, "10.11.12.13") == VERSIONS
    assert len(calls) == 4 and len(commands) == 2 and commands[1] == "closed"
    assert "/usr/bin/dpkg-query" in commands[0] and "sudo" not in commands[0]
    assert reader._versions("main", b"robopi-addon\tconfig-files\t1.0\n") == {}
    state.source_kind = "simulated"
    with pytest.raises(ValueError, match="实机"):
        reader.read(ctx, reader.HEAD_IP)
    state.source_kind, state.robot_id = "ros2", "SOMEONE-ELSE"
    with pytest.raises(ValueError, match="身份"):
        reader.read(ctx, reader.HEAD_IP)
    assert len(calls) == 4 and len(commands) == 2


@pytest.mark.parametrize("address", ["", "1.2.3.4", "::1", "127.0.0.1", "10.0.0.1:5555", "10.1.2.3;reboot",
                                     "192.168.137.250", "192.168.137.4", "192.168.137.2", "localhost"])
def test_bad_addresses_never_reach_a_transport(address):
    with pytest.raises(ValueError):
        reader.read({}, address)


@pytest.mark.parametrize("issue", ["wrong-model", "no-adb", "timeout", "wrong-package", "not-authorized"])
def test_failed_head_does_not_borrow_a_version_or_lose_main_and_nx(monkeypatch, issue):
    monkeypatch.setattr(reader, "_main", lambda _: VERSIONS["main"]["versions"])

    def adb(*args):
        if reader.NX_IP + ":5555" in args:
            if args[0] == "connect":
                return f"connected to {args[1]}\n".encode()
            return b"NVIDIA Jetson Orin NX\0\n" + _raw("nx")
        if issue == "no-adb":
            raise FileNotFoundError()
        if issue == "timeout":
            raise subprocess.TimeoutExpired("adb", 5)
        if issue == "not-authorized":
            return b"failed to connect\n"
        if args[0] == "connect":
            return f"connected to {args[1]}\n".encode()
        if issue == "wrong-package":
            return b"OrangePi Zero3W\0\n" + _raw("main")
        return b"NVIDIA Jetson Orin NX\0\n" + _raw("head")
    monkeypatch.setattr(reader, "_adb", adb)
    data = reader.read({}, reader.HEAD_IP)
    assert data["main"] == VERSIONS["main"] and data["nx"] == VERSIONS["nx"]
    assert not data["head"]["versions"] and "诊断编号" in data["head"]["error"]


def test_station_is_native_only_and_rechecks_the_authenticated_connection(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from rp1_monitor.deploy_policy import station_headers
    from rp1_monitor.station import StationConnection, create_station_app

    folder = tmp_path / "station"
    api_app = create_station_app(folder)
    manager = api_app.state.station
    url = "http://127.0.0.1:18980"
    client = TestClient(api_app, base_url=url)
    context = {"station_url": url, "robot_id": ROBOT, "station_token_file": folder / "viewer-token.txt",
               "relay_url": "http://127.0.0.1:9305"}
    headers = station_headers(context)
    request = {"robot_id": ROBOT, "relay_url": context["relay_url"]}
    path = "/api/v1/station/head-main-versions"
    assert client.post(path, json=request, headers={"Authorization": headers["Authorization"]}).status_code == 403
    assert client.post(path, json=request, headers={**headers, "Origin": url}).status_code == 403
    assert client.post(path, json={**request, "command": "invalid"}, headers=headers).status_code == 422
    state, commands, tunnel = _fake_tunnel(monkeypatch)
    tunnel.transport.is_active = lambda: True
    connection = StationConnection(tunnel, vars(state), "robo@robot.test", ("robot.test", 22, 8891),
                                   relay_url=context["relay_url"])
    monkeypatch.setattr(manager, "connections", {ROBOT: connection})
    wrong = {**request, "relay_url": "http://127.0.0.1:7777"}
    assert client.post(path, json=wrong, headers=headers).status_code == 409
    assert not commands
    monkeypatch.setattr(reader.httpx, "Client", lambda **kwargs: nullcontext(client))
    assert reader._main(context) == VERSIONS["main"]["versions"]
    pings = "/api/v1/station/head-main-pings"
    assert client.post(pings, json=request, headers={"Authorization": headers["Authorization"]}).status_code == 403
    assert client.post(pings, json=request, headers={**headers, "Origin": url}).status_code == 403
    assert client.post(pings, json={**request, "target": "invalid"}, headers=headers).status_code == 422
    assert client.post(pings, json=wrong, headers=headers).status_code == 409
    monkeypatch.setattr(reader, "_ssh_output", lambda *args: b"4 packets transmitted, 4 received")
    data = net._main(context)
    assert set(data) == {"main_nx", "main_head"} and net.passed(data) == 2

    def switch(*args):
        manager.connections.clear()
        return {}
    monkeypatch.setattr(reader, "read_ssh", switch)
    assert client.post(path, json=request, headers=headers).status_code == 409
    assert client.post(pings, json=request, headers=headers).status_code == 409


def test_operator_round_trip_and_different_sn_never_share_drafts(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QDialog, QTableWidget

    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    ctx = {"connected": True, "robot_id": ROBOT, "station_url": "http://127.0.0.1:12345"}
    panel = FactoryPanel(lambda: "", tmp_path, lambda: ctx)
    jobs = []

    def enqueue(operation, complete, **kwargs):
        jobs.append((operation(), complete))
    monkeypatch.setattr(reader, "read", lambda context, address: deepcopy(VERSIONS))
    monkeypatch.setattr(net, "run", lambda context, address: (deepcopy(VERSIONS), _passing_links()))
    monkeypatch.setattr(panel, "_job", enqueue)
    try:
        panel.model.setCurrentIndex(panel.head_model_index)
        panel.sn_edit.setEditText(SN)
        panel.open_sn()
        assert panel.store.model_label(SN) == "28轴＋交互头"
        assert panel.model.currentData() == 28 and panel.workbench.case_items["SYS-011"].text(1) == "不适用"
        assert panel.workbench.case_items["SYS-013"].text(1) == "未测"
        panel.head_button.click()
        assert panel.workbench.current_code == "SYS-016"
        page = panel.workbench.head_page
        page.address.setText(VERSIONS["head"]["address"])
        assert not page.save_button.isEnabled()
        page.read_button.click()
        data, done = jobs.pop()
        ctx["generation"] = 2
        with pytest.raises(ValueError, match="连接"):
            done(data)
        assert not head.current(panel.store, SN)["history"]
        assert set(page.choices) == {"yaw", "pitch"}
        assert all(x[-1].text() == "未测试" for x in page.network_cells.values())
        page.network_button.click()
        assert all(x[-1].text() == "测试中" for x in page.network_cells.values())
        data, done = jobs.pop()
        done(data)
        assert len(page.network_cells) == 6 and page.network_progress.text() == "6/6 方向无丢包"
        for cells in page.network_cells.values():
            assert [x.text() for x in cells] == ["4/4", "0%", "—", "通过"]
        assert page.version_labels["main"][0].text() == "1.8.28-2"
        assert page.version_labels["nx"][0].text() == "39.2.1-4"
        assert page.version_labels["head"][0].text() == "0.4.47"
        for choice in page.choices.values():
            choice.setCurrentIndex(choice.findData("pass"))
        page.address.setText("10.11.12.99")
        page.save_button.click()
        assert "IP" in page.feedback.text() and set(head.current(panel.store, SN)["checks"]) == {"network"}
        page.address.setText(VERSIONS["head"]["address"])
        page.read_button.click()
        assert not jobs
        page.save_button.click()
        assert "通过 3/5" in panel.head_button.text()
        from rp1_monitor import head_check_io
        monkeypatch.setattr(head_check_io, "quick", lambda context, ip: (deepcopy(VERSIONS), passing_av()))
        page.quick_button.click()
        data, done = jobs.pop()
        done(data)
        assert not page.confirm_panel.isHidden() and page.last["quick"].text() == "待现场确认"
        assert all("通过" in label.text() for label in page.av_labels.values())
        assert "通过 3/5" in panel.head_button.text()
        page.confirm_good.click()
        assert page.confirm_panel.isHidden() and page.last["quick"].text() == "通过"
        assert "通过 4/5" in panel.head_button.text()
        modes = []

        def simulated_listener(*args, quick):
            modes.append(quick)
            return deepcopy(VERSIONS), quick_pad() if quick else passing_pad(), ""

        monkeypatch.setattr(pad_io, "run", simulated_listener)
        assert page.gamepad_button.text() == "一键测试手柄穿透"
        assert page.pad_advanced.menu().actions() == [page.full_gamepad_action]
        assert "27" in page.full_gamepad_action.text()
        page.gamepad_button.click()
        dialog = page.gamepad_dialog
        data, done = jobs.pop()
        done(data)
        assert modes == [True] and dialog.quick and not dialog.running
        assert set(dialog.cells) == {"a", "stick", "release"}
        assert "快检通过" in dialog.hint.text() and "手柄穿透快检 通过" in panel.result_summary.head_summary.text()
        assert "已复位" == dialog.cells["release"][-1].text()
        dialog.accept()
        page.full_gamepad_action.trigger()
        dialog = page.gamepad_dialog
        data, done = jobs.pop()
        done(data)
        assert modes == [True, False] and not dialog.quick and len(dialog.cells) == 27
        assert not dialog.running and dialog.cells["lt"][-1].text() == "已穿透"
        dialog.accept()
        assert "通过 5/5" in panel.head_button.text()
        assert all(c.currentIndex() == 0 for c in page.choices.values())
        monkeypatch.setattr(pad_io, "run", lambda *args, **kw: (deepcopy(VERSIONS), failing_pad(), ""))
        page.full_gamepad_action.trigger()
        dialog = page.gamepad_dialog
        data, done = jobs.pop()
        done(data)
        assert dialog.cells["a"][-1].text() == "串到 B"
        assert page.pad_details.isEnabled()
        dialog.accept()
        assert "有不通过项" in panel.head_button.text()
        assert "手柄映射 不通过" in panel.result_summary.head_summary.text()
        assert "机身通过" in panel.workbench.pass_count.text()
        assert page.last["network"].text() == "通过" and page.last["gamepad"].text() == "不通过"
        tables = []
        monkeypatch.setattr(QDialog, "exec", lambda dialog: tables.append(dialog.findChild(QTableWidget).rowCount()))
        page.history_button.click()
        assert tables == [9 + 2 + (3 + 5 + 1) + (3 + 1 + 3) + 2 * (3 + 1 + 27)]
        page.note.setText("未保存")
        page.choices["pitch"].setCurrentIndex(1)
        panel.store.set_model_dof("WITHOUTH", 28)
        panel.activate_sn("WITHOUTH")
        assert panel.model.currentIndex() == panel.model.findData(28)
        assert panel.head_button.isHidden() and "SYS-016" not in panel.workbench.case_items
        assert panel.result_summary.head_summary.isHidden()
        assert not panel.select_case("SYS-016")
        assert panel.workbench.current_code == "SYS-001"
        panel.activate_sn(SN)
        assert panel.model.currentIndex() == panel.head_model_index
        assert page.choices["pitch"].currentIndex() == 0 and not page.note.text()
        assert page.last["gamepad"].text() == "不通过"
        panel.head_button.click()
        page.read_button.click()
        data, done = jobs.pop()
        panel.activate_sn("WITHOUTH")
        with pytest.raises(ValueError, match="SN"):
            done(data)
        assert not head.current(panel.store, "WITHOUTH")["history"]
        panel.activate_sn(SN)
        panel.model.setCurrentIndex(0)
        assert panel.model.currentIndex() == panel.head_model_index
        panel.sn_edit.setEditText("NEW-BODY")
        panel.model.setCurrentIndex(0)
        panel.open_sn()
        assert panel.store.model_label("NEW-BODY") == "24轴"
        assert panel.store.model_label(SN) == "28轴＋交互头"
    finally:
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


def test_re_read_same_versions_is_not_a_retest_or_a_carry_across_upgrades(store):
    from rp1_monitor.local_records import LocalRecordIndex
    from rp1_monitor.upload_ledger import UploadLedger

    uid = head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    head.save_results(store, SN, ROBOT, CYCLE, uid, {"quick": "fail"})
    head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    assert head.current(store, SN)["checks"]["quick"]["result"] == "fail"
    upgraded = deepcopy(VERSIONS)
    upgraded["head"]["versions"]["roboparty-headapp"] = "0.4.45"
    head.save_versions(store, SN, ROBOT, CYCLE, upgraded)
    assert not head.current(store, SN)["checks"]
    head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    assert not head.current(store, SN)["checks"]
    index = LocalRecordIndex(store, UploadLedger(store.directory))
    index.refresh()
    result, = index.list({"model": "28轴＋交互头"})
    assert result.sn == SN and not index.list({"model": "28轴"})


def test_portable_facts_contain_head_record_only_for_head_samples(store, tmp_path):
    ledger_sync.ensure(store)
    head.save_versions(store, SN, ROBOT, CYCLE, VERSIONS)
    head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, failing_pad())
    work = tmp_path / "staging"
    work.mkdir()
    metadata, _blocks = ledger_evidence.prepare(store, SN, CYCLE, work)
    assert metadata["model"] == "28轴"
    facts = json.loads((work / "facts.json").read_text())
    assert facts["tables"] == ledger_evidence.items(store, SN)
    assert facts["tables"]["sn_interactive_heads"] == [{"sn": SN}]
    assert len(facts["tables"]["interactive_head_records"]) == 2
    assert all(r["row_key"] != "SYS-016" for r in facts["rows"])
    other = tmp_path / "regular"
    other.mkdir()
    store.set_model_dof("BODY", 28)
    ledger_evidence.prepare(store, "BODY", "BODY#1", other)
    body = json.loads((other / "facts.json").read_text())
    assert body["tables"] == ledger_evidence.items(store, "BODY")
    assert not {"sn_interactive_heads", "interactive_head_records"} & set(body["tables"])


def test_head_only_retest_is_backed_up_and_restored_at_a_second_station(lab, tmp_path):
    api, service = lab
    api.interactive_head_backup_contract = 1
    with closing(FactoryStore(tmp_path / "old")) as store:
        store.set_model_dof(SN, 28, interactive_head=True)
        ledger_sync.ensure(store)
        store.manual_preview = (SN, ROBOT, "ros2")
        store.save_light_observation(SN, True)
        ledger_sync.record_local(store, SN)
        state = ledger_sync.sync_backend(store, api, SN)
        for result in (passing_pad(), failing_pad()):
            head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, result)
            receipt = ledger_evidence.sync(store, api, SN, state, "tester")
            assert receipt["complete"] and receipt["head_scope"] == "platform"
        assert len(api.backups) == 2
        expected = head.current(store, SN)
    for _ in range(2):
        synced = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert not synced["problems"] and synced["backup"]["complete"]
        with closing(FactoryStore(tmp_path / "new")) as other:
            assert other.model_label(SN) == "28轴＋交互头"
            assert head.current(other, SN) == expected
            assert head.current(other, SN)["checks"]["gamepad"]["result"] == "fail"
    assert not api.submissions
