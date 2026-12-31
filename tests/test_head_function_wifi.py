"""Synthetic ADB/stdin, factory archive and Qt flows. No attached hardware or live services."""
import json
import subprocess
import threading
import time
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from gamepad_fixtures import quick_pad
from PySide6.QtWidgets import QApplication
from test_interactive_head import CYCLE, ROBOT, SN, VERSIONS, _passing_links, passing_av
from test_interactive_head import store as store
from test_wifi_205 import reading

from rp1_monitor import (
    head_archive,
    head_check_io,
    head_checks,
    head_versions,
    ledger_evidence,
    ledger_sync,
    wifi_device,
    wifi_session,
)
from rp1_monitor import interactive_head as head
from rp1_monitor.desktop_factory import FactoryPanel
from rp1_monitor.desktop_wifi import WifiDialog
from rp1_monitor.head_checks import SSID

BOARDS = deepcopy(VERSIONS)
BOARDS["head"]["address"] = head_versions.HEAD_IP
WIFI_OK = dict(device="wlan0", ssid=SSID, ipv4="10.10.0.27", signal=72, reason="connected", incident="")
WIFI_BAD = dict(WIFI_OK, ipv4="", reason="no_ip")
AV = "\n".join(passing_av()["lines"])


def append(store, kind, data):
    return head.save_measurement(store, SN, ROBOT, CYCLE, BOARDS, kind, data)


def confirm(store, uid, status="pass"):
    return head.save_results(store, SN, ROBOT, CYCLE, uid, {"av_observation": status})


def complete(store):
    head.save_versions(store, SN, ROBOT, CYCLE, BOARDS, pings=_passing_links())
    head.save_gamepad(store, SN, ROBOT, CYCLE, BOARDS, quick_pad())
    append(store, "head_wifi", WIFI_OK)
    uid = append(store, "av", passing_av())
    confirm(store, uid)
    head.save_results(store, SN, ROBOT, CYCLE, uid, {"yaw": "pass", "pitch": "pass"})


@pytest.mark.parametrize("rc,raw,expected", [
    (0, AV, "pass"), (0, AV.replace("✅ 麦克风", "⏭️ 麦克风"), "incomplete"),
    (0, AV.replace("✅ 麦克风", "❌ 麦克风"), "fail"),
    (0, AV.replace("回放完成", "未回放"), "incomplete"),
    (0, AV.replace("7 种图案播放完成（请目视确认）", ""), "incomplete"),
    (0, AV.replace("4 通过", "3 通过"), "incomplete"),
    (0, AV.split("\n", 1)[1], "incomplete"),
    (0, AV + "\n" + AV.splitlines()[0], "incomplete"),
    (0, AV + "\n[quick] 警告: 恢复失败", "incomplete"),
    (0, "", "incomplete"), (1, AV, "fail"), (124, AV, "incomplete"),
    (75, "", "incomplete"), (127, "", "incomplete"),
])
def test_program_pass_requires_all_lines_and_consistent_summary(store, rc, raw, expected):
    data = head_check_io.av_receipt(rc, "diagnostic token=mock-credential\n" + raw)
    assert "mock-credential" not in str(data)
    assert head_checks.assess_av(data)[0] == expected
    uid = append(store, "av", data)
    current = head.current(store, SN)["checks"]["quick"]
    assert current["result"] == ("pending" if expected == "pass" else expected)
    if expected != "pass":
        with pytest.raises(ValueError):
            confirm(store, uid)
    else:
        confirm(store, uid, "fail")
        assert head.current(store, SN)["checks"]["quick"]["result"] == "fail"
        with pytest.raises(ValueError):
            confirm(store, uid, "pass")


def test_new_run_replaces_confirmation_and_historical_pass_does_not_promote(store, tmp_path):
    complete(store)
    snap = head.current(store, SN)
    assert head.summary(snap) == "通过 5/5"
    assert head.acceptance(snap, {"SYS-014": "通过", "SYS-015": "通过"})["status"] == "通过"
    pending = append(store, "av", passing_av())
    head.save_versions(store, SN, ROBOT, CYCLE, BOARDS)
    assert head.current(store, SN)["checks"]["quick"]["result"] == "pending"
    confirm(store, pending)
    stale = append(store, "av", passing_av())
    append(store, "av", head_check_io.av_receipt(1, AV.replace("✅ 屏幕", "❌ 屏幕")))
    with pytest.raises(ValueError):
        confirm(store, stale)
    append(store, "head_wifi", WIFI_BAD)
    snap = head.current(store, SN)
    assert head.head_wifi_status(snap) == "不通过"
    assert snap["checks"]["quick"]["result"] == "fail"
    assert snap["checks"]["yaw"]["result"] == "pass"
    assert head.acceptance(snap, {})["status"] == "不通过"
    report = store.export_test_report(SN, tmp_path).read_text()
    assert "整机最终结论　不通过" in report and "音视频程序明细" in report and "退出码 1" in report
    assert "SYS-014 交互头" in report and "未取得有效无线 IPv4" in report
    csv = head.export_csv(snap, tmp_path).read_text(encoding="utf-8-sig")
    assert "SYS-014," in csv and "交互头 Wi-Fi" in csv and "10.10.0.27" in csv and "麦克风" in csv
    old = head.save_versions(store, SN, ROBOT, CYCLE, BOARDS)
    head.save_results(store, SN, ROBOT, CYCLE, old, {"quick": "pass"})
    assert head.current(store, SN)["checks"]["quick"]["result"] != "pass"


@pytest.mark.parametrize("board,package", [(k, n) for k, values in head.REQUIRED.items() for n in values])
def test_both_newer_and_missing_block_and_cannot_reuse_prior_tests(store, board, package):
    complete(store)
    mismatch = deepcopy(BOARDS)
    mismatch[board]["versions"][package] += ".1"
    head.save_versions(store, SN, ROBOT, CYCLE, mismatch)
    snap = head.current(store, SN)
    assert not snap["checks"] and "版本不符" in head.summary(snap)
    del mismatch[board]["versions"][package]
    head.save_versions(store, SN, ROBOT, CYCLE, mismatch)
    assert "版本未读全" in head.summary(head.current(store, SN))
    head.save_versions(store, SN, ROBOT, CYCLE, BOARDS)
    assert not head.current(store, SN)["checks"]


@pytest.mark.parametrize("value", ["", "192.168.137.3", "192.168.137.4", "127.0.0.1",
                                    "169.254.1.2", "0.0.0.0", "::1", "224.0.0.3"])
def test_cannot_substitute_wired_or_unusable_ip(store, value):
    with pytest.raises(ValueError):
        append(store, "head_wifi", dict(WIFI_OK, ipv4=value))
    with pytest.raises(ValueError):
        append(store, "head_wifi", dict(WIFI_OK, ssid="wrong"))
    with pytest.raises(ValueError):
        append(store, "head_wifi", dict(WIFI_OK, password="mock-only"))
    with pytest.raises(ValueError):
        head.save_measurement(store, SN, ROBOT, CYCLE, VERSIONS, "head_wifi", WIFI_OK)


def test_wireless_scope_and_final_submission_guard(store, monkeypatch):
    ledger_sync.ensure(store)
    complete(store)
    records = [dict(origin="local", record=dict(code=code, saved="2026-12-01T00:00:01Z", verdict="通过"))
               for code in ("SYS-014", "SYS-015")]
    monkeypatch.setattr(ledger_sync, "_wireless_candidates", lambda *a: (records, "matched"))
    state = dict(sn=SN, model="28轴", cycle_id=CYCLE, overall_if_submitted="通过", problems=[],
                 rows=[dict(row_key=k, applicable=True, original="通过") for k in head.BODY_CODES],
                 review_contract=1, backup_contract=1, unified_submission_contract=1,
                 interactive_head_backup_contract=1, interactive_head_report_contract=1,
                 submission_preflight_contract=1, interactive_head_checks_contract=1)
    backup = dict(complete=True, fingerprint="a" * 64, head_scope="platform",
                  head_review=head.report_review(head.current(store, SN), extended=True))
    ledger_sync._wireless_review(store, state, ROBOT, 1)
    assert state["head_gate"]["status"] == "通过" and not ledger_sync.submission_issue(state, backup)
    first = state["head_gate"]["digest"]
    for key in ("interactive_head_backup_contract", "interactive_head_report_contract",
                "interactive_head_checks_contract", "submission_preflight_contract"):
        assert "平台尚未支持" in ledger_sync.submission_issue(dict(state, **{key: True}), backup)
    assert "备份缺少" in ledger_sync.submission_issue(state, dict(backup, head_review={"schema": 1}))
    state["rows"][-1]["original"] = "不适用"
    ledger_sync._wireless_review(store, state, ROBOT, 1)
    assert "机身必测项" in ledger_sync.submission_issue(state, backup)
    state["rows"][-1]["original"] = "通过"
    append(store, "head_wifi", WIFI_BAD)
    ledger_sync._wireless_review(store, state, ROBOT, 1)
    assert state["head_gate"]["digest"] != first
    assert "交互头 Wi-Fi 不通过" in ledger_sync.submission_issue(state, backup)
    assert not ledger_sync.submission_issue(state, backup, final=False)
    append(store, "head_wifi", WIFI_OK)
    records.pop()
    ledger_sync._wireless_review(store, state, ROBOT, 1)
    assert "主控 AP 热点 未测试" in ledger_sync.submission_issue(state, backup)
    state.pop("head_gate")
    assert not ledger_sync.submission_issue(state, backup)


def test_only_explicit_head_av_command_and_guarded_wireless_stdin(monkeypatch):
    calls = []
    secret = "mock-fixture-space !$(date)"
    boot = str(uuid4())
    monkeypatch.setattr(head_versions, "read", lambda ctx, addr: BOARDS)
    monkeypatch.setattr(head_versions, "_adb", lambda *args: f"Orange Pi Zero 3W\0\n{boot}\n0\n".encode())
    def run(args, **kwargs):
        assert args[1:5] == ["-s", "192.168.137.3:5555", "shell", "-T"]
        assert boot in args[-1] and secret not in str(args)
        cmd = args[-1]
        raw = ""
        if "selfcheck" in cmd:
            assert "roboparty-head-toolkit selfcheck quick" in cmd and "--motor" not in cmd
            raw = AV
        elif "DEVICE,TYPE" in cmd:
            raw = "eth0:ethernet\nwlan0:wifi"
        elif "radio wifi" in cmd:
            raw = "enabled"
        elif "ACTIVE,SSID,SIGNAL" in cmd:
            raw = "yes:RoboParty_5G:72" if any("passwd-file" in c for c in calls) else "no:RoboParty_5G:72"
        elif "connection add" in cmd:
            assert "save no" in cmd and "passwd-file /dev/stdin" in cmd
            assert kwargs["input"] == ("802-11-wireless-security.psk:" + secret + "\n").encode()
        elif "addr show dev wlan0" in cmd:
            raw = "3: wlan0 inet 10.10.0.27/24 scope global wlan0"
        else:
            raise AssertionError(cmd)
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=raw.encode())
    monkeypatch.setattr(subprocess, "run", run)
    assert head_check_io.quick({}, head_versions.HEAD_IP)[1] == passing_av()
    assert head_check_io.wifi({}, secret, threading.Event())[1] == WIFI_OK
    assert head_check_io.wifi({}, secret, threading.Event())[1] == WIFI_OK
    assert len([c for c in calls if "passwd-file" in c]) == 1


def test_immutable_archive_recomputes_observation_and_wifi(store):
    complete(store)
    with store.lock:
        rows = [head_archive.pack(r) for r in store.db.execute("SELECT * FROM interactive_head_records")]
    assert len(head_archive.merge(SN, ROBOT, rows[::-1], rows)) == len(rows)
    raw = next(r for r in rows if "av" in r["payload"])
    raw["payload"]["av"]["exit_code"] = 1
    raw["sha256"] = head_archive._digest({k: v for k, v in raw.items() if k != "sha256"})
    with pytest.raises(ValueError):
        head_archive.merge(SN, ROBOT, rows)


def test_both_and_independent_retests_simulated_qt(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    context = dict(robot_id="fixture", connected=True, station_url="http://127.0.0.1:12345")
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path, lambda: context)
    seen = []
    dialog = None

    def primary(ctx, request, password, result, *_):
        seen.append(request["action"])
        if request["action"] == "scan":
            result["networks"] = [dict(ssid=SSID, freq=5785, signal=80, security="WPA2", supported=True)]
        else:
            result.update(sta=dict(device="wlan0"), gateway=dict(sent=100, received=100),
                          connect_ms=135, dhcp_ms=4, restored=True)

    def secondary(ctx, password, cancel):
        assert password == "mock-ssid-test" and not cancel.is_set()
        seen.append("head")
        return BOARDS, WIFI_OK if seen.count("head") == 1 else WIFI_BAD

    def wait():
        limit = time.monotonic() + 4
        while dialog.worker and time.monotonic() < limit:
            app.processEvents()
            time.sleep(.005)
        assert dialog.worker is None

    try:
        panel.model.setCurrentIndex(panel.head_model_index)
        panel.sn_edit.setEditText(SN)
        panel.open_sn()
        panel.set_frame(dict(source_kind="ros2", stream_id="A", robot_id="fixture"))
        panel.bind_image(panel.image_session(), reading())
        assert panel.select_case("SYS-014")
        monkeypatch.setattr(panel, "validate_motor_maintenance_context", lambda ctx: None)
        monkeypatch.setattr(wifi_session, "run", primary)
        monkeypatch.setattr(head_check_io, "wifi", secondary)
        dialog = WifiDialog(panel, "SYS-014")
        wait()
        assert dialog.both.isEnabled() and dialog.ssid.currentData() == SSID
        dialog.secret.setText("mock-ssid-test")
        dialog.password.setText("mock-main-test")
        dialog.both.click()
        wait()
        assert seen == ["scan", "sta", "head"]
        assert not dialog.password.text() and not dialog.secret.text()
        assert "10.10.0.27" in dialog.output.toPlainText()
        assert panel.workbench.case_items["SYS-014"].text(1) == "通过"
        assert len(panel.store.wifi_history(SN)) == 1
        dialog.secret.setText("mock-ssid-test")
        dialog.only_head.click()
        wait()
        assert len(panel.store.wifi_history(SN)) == 1
        assert seen[-2:] == ["head", "head"]
        assert head.head_wifi_status(head.current(panel.store, SN)) == "不通过"
        assert panel.workbench.case_items["SYS-014"].text(1) == "不通过"
        dialog.secret.setText("mock-ssid-test")
        dialog.password.setText("mock-main-test")
        dialog.begin.click()
        wait()
        assert len(panel.store.wifi_history(SN)) == 2 and seen[-1] == "sta"
        assert panel.workbench.case_items["SYS-014"].text(1) == "不通过"
        def main_failure(*_):
            raise ValueError("simulated gateway error")

        monkeypatch.setattr(wifi_session, "run", main_failure)
        dialog.secret.setText("mock-ssid-test")
        dialog.password.setText("mock-main-test")
        dialog.both.click()
        wait()
        assert len(panel.store.wifi_history(SN)) == 3
        assert seen[-1] == "head" and len(head.current(panel.store, SN)["history"]) == 3
        assert "主控" in dialog.message.text() and "交互头" in dialog.message.text()
        data = json.dumps([head.current(panel.store, SN), panel.store.wifi_history(SN)])
        assert "mock-ssid-test" not in data and "mock-main-test" not in data
    finally:
        if dialog:
            dialog.close()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_wifi_roaming_and_disconnect_do_not_count_dhcp_from_another_network():
    packets = iter(["yes:RoboParty_5G:70", "3: wlan0 inet 10.20.0.27/24 scope global wlan0", "yes:OTHER:82"])
    radio = SimpleNamespace(read=lambda cmd: next(packets))
    assert head_check_io._wireless_state(radio, "wlan0") == (False, "", None)


def test_report_and_platform_facts_require_both_wireless_sources_and_formal_rp002(store, tmp_path):
    ledger_sync.ensure(store)
    complete(store)
    rp = dict(reading(), robot_id=ROBOT, report_id=str(uuid4()), id="RP002", message="fixture",
              created_at="2026-12-17T00:00:00+00:00", tui_version="synthetic")
    env = rp["factory_observations"]["environment"]
    data = dict(sn=SN, robot_id=ROBOT, source_kind="ros2", environment=env, image=wifi_device.image_key(env),
                status="已测量", restored=True, sta=dict(ssid=SSID))
    link = dict(sent=100, received=100)
    store.save_wifi(dict(data, code="SYS-014", gateway=link))
    store.save_wifi(dict(data, code="SYS-015", idle=link, up=link, down=link, recovery=link))
    snap = head.current(store, SN)
    assert "待本轮 RP002 核验" in head.main_wireless(store, snap)["SYS-014"]
    store.save_board_snapshot(SN, ROBOT, "ros2", {"RP002": rp}, batch_id=str(uuid4()))
    assert head.main_wireless(store, snap) == {"SYS-014": "通过", "SYS-015": "通过"}
    assert head.acceptance(snap, head.main_wireless(store, snap))["status"] == "通过"
    store.save_wifi(dict(data, code="SYS-014", gateway=dict(sent=100, received=78), status="有丢包"))
    assert head.main_wireless(store, snap)["SYS-014"] == "不通过"
    html = store.export_test_report(SN, tmp_path).read_text()
    assert "整机最终结论　不通过" in html and "无线专项 · 当前结果" not in html
    assert "2.0.5 主控无线 · 历次实测记录" in html
    assert "10.10.0.27" in html and "SYS-014 交互头" in html
    meta, _ = ledger_evidence.prepare(store, SN, CYCLE, tmp_path)
    assert meta["robot_id"] == ROBOT and meta["model"] == "28轴"
    facts = json.loads((tmp_path / "facts.json").read_text())
    tables = facts["tables"]
    assert tables["sn_interactive_heads"][0]["sn"] == SN and len(tables["wifi_tests"]) == 3
    rows = [json.loads(r["payload"]) for r in tables["interactive_head_records"]]
    assert len(rows) == 6
    assert any(r.get("head_wifi") == WIFI_OK for r in rows)
    assert any(r.get("av") == passing_av() for r in rows)
    assert any(r.get("changes") == {"av_observation": "pass"} for r in rows)
    assert any(r.get("changes") == {"yaw": "pass", "pitch": "pass"} for r in rows)
