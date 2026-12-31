"""Synthetic USB inventories. No real boards, ADB servers or network calls."""
from contextlib import closing
from copy import deepcopy
from uuid import uuid4

import httpx
import pytest
from test_board_batch import SN, read_status, reports
from test_board_batch import board_link as board_link
from test_image_compatibility import observation

from rp1_monitor import head_usb, head_versions
from rp1_monitor.factory_board_profile import default_board_profile, factory_board_view
from rp1_monitor.factory_store import FactoryStore

RAW = b"NVIDIA Jetson Orin NX\0\n1-1\t05e3\t0610\t09\t480\n2-2\t05e3\t0620\t09\t5000\nEND\n"
ROBOT = "RP-1"
MAIN = [dict(vendor_id="1a40", product_id="0101", speed_mbps=480, device="2-1"),
        dict(vendor_id="1209", product_id="2323", speed_mbps=480, device="2-2")]


def inputs():
    inv = observation("2.0.5", "RP011", "1.0", {"devices": deepcopy(MAIN)}, status="needs_review")
    hub = observation("2.0.5", "RP012", "1.1", {"hubs": []}, status="fail")
    return {r["id"]: dict(r, source_kind="ros2", robot_id=ROBOT) for r in (inv, hub)}


def fake_adb(monkeypatch, raw=RAW):
    calls = []

    def adb(*args):
        calls.append(args)
        if args == ("connect", "192.168.137.4:5555"):
            return b"connected to 192.168.137.4:5555"
        assert args == ("-s", "192.168.137.4:5555", "shell", head_usb.COMMAND)
        return raw

    monkeypatch.setattr(head_versions, "_adb", adb)
    return calls


def make_proof(reports, batch_id):
    result = {}
    for key, row in reports.items():
        target = dict(sn=SN, batch_id=batch_id, check=key, robot_id=ROBOT, job_id="fixture")
        job = dict(job_id="fixture", state="completed", report_id=row["report_id"])
        result[key] = head_usb.for_completed(target, dict(robot_id=ROBOT, source_kind="ros2", job=job, enabled=True))
    return result


def test_external_hubs_only_on_nx_and_main_usb_can_stays_on_main(monkeypatch):
    calls = fake_adb(monkeypatch)
    reports = inputs()
    links = make_proof(reports, str(uuid4()))
    assert len(calls) == 4
    profile = default_board_profile()

    def view(key, usb):
        return factory_board_view(key, reports[key], profile, reports, nx_usb=usb)

    for key in reports:
        assert view(key, None).label == "不通过"
        assert view(key, {}).label == "未完成"
        assert view(key, links).label == "通过"
        assert "NX" in view(key, links).text()
        invalid = deepcopy(links)
        invalid[key]["report_id"] = str(uuid4())
        assert view(key, invalid).label == "未完成"
    assert "RK3588" in view("RP011", links).text()
    reports["RP011"]["details"]["devices"].pop()
    assert view("RP011", links).label == "不通过" and "USB-CAN" in view("RP011", links).summary
    reports = inputs()
    reports["RP011"]["result"] = reports["RP012"]["result"] = "error"
    assert all(view(key, links).label != "通过" for key in reports)


@pytest.mark.parametrize("raw,expected", [
    (RAW.replace(b"5000", b"480"), "不通过"),
    (RAW.replace(b"09\t5000", b"00\t5000"), "不通过"),
    (RAW.replace(b"2-2", b"usb2"), "未完成"),
    (RAW.replace(b"2-2", b"1-1"), "未完成"),
    (RAW.replace(b"Jetson Orin NX", b"Orange Pi"), "未完成"),
    (RAW[:-5], "未完成"),
    (RAW.split(b"\n")[0] + b"\nEND\n", "不通过"),
])
def test_missing_slow_malformed_and_wrong_board(monkeypatch, raw, expected):
    fake_adb(monkeypatch, raw)
    reports = inputs()
    usb = make_proof(reports, str(uuid4()))
    for key, row in reports.items():
        assert factory_board_view(key, row, default_board_profile(), reports, nx_usb=usb).label == expected


def test_autosave_reopen_new_run_and_old_receipt_are_separate(tmp_path, monkeypatch):
    fake_adb(monkeypatch)
    reports = inputs()
    batch = str(uuid4())
    usb = make_proof(reports, batch)
    originals = deepcopy(reports)
    with closing(FactoryStore(tmp_path / "store")) as store:
        store.set_model_dof(SN, 28, interactive_head=True)
        for key, report in reports.items():
            saved = store.save_board_snapshot(SN, ROBOT, "ros2", {key: report}, batch_id=batch, nx_usb={key: usb[key]})
            assert saved["assessment"]["checks"][key]["label"] == "通过"
        assert saved["assessment"]["nx_usb"] == usb
        rows = {row["source_id"]: row for row in store.report_rows(SN) if row["source_id"] in reports}
        assert set(rows) == set(reports)
        assert all(row["verdict"] == "通过" and "NX" in row["actual_result"] for row in rows.values())
        assert originals == reports
        assert {row["id"]: row["latest"] for row in saved["checks"] if row["latest"]} == originals
        retried = store.save_board_snapshot(SN, ROBOT, "ros2", reports, batch_id=batch)
        assert retried["board_batch"] == saved["board_batch"]
    with closing(FactoryStore(tmp_path / "store")) as store:
        assert store.board_snapshot(SN)["assessment"]["nx_usb"] == usb
        other = store.save_board_snapshot(SN, ROBOT, "ros2", inputs(), batch_id=str(uuid4()), nx_usb=usb)
        assert not other["assessment"]["nx_usb"]
        assert all(other["assessment"]["checks"][key]["label"] == "未完成" for key in reports)


def test_only_completed_matching_jobs_in_head_mode_poll_nx(board_link, monkeypatch):
    link, data = board_link, reports()
    p = link.panel
    p.head_sn = SN
    p.native_context = lambda: dict(connected=True, robot_id=ROBOT, relay_url=link.url)
    calls = fake_adb(monkeypatch)
    data.update(inputs())
    for key, report in data.items():
        if key == "RP013":
            break
        worker = link.workers[-1]
        assert worker.body["plugin_id"] == key
        worker.reply(dict(job_id=key))
        query = read_status(link)
        job = dict(job_id=key, plugin_id=key, state="completed", report_id=report["report_id"])
        reply = dict(link.frame, job=job, checks=[dict(id=key, latest=report)])
        if key in head_usb.CHECKS:
            target = query.nx_target
            assert target["batch_id"] == p.batch_id and target["sn"] == SN
            for wrong in (None, dict(reply, enabled=False), dict(reply, job="bad"),
                          dict(reply, source_kind="simulated"), dict(reply, robot_id="OTHER"),
                          dict(reply, job=dict(job, job_id="other")), dict(reply, job=dict(job, state="running"))):
                assert head_usb.for_completed(target, wrong) is None
            query.nx_proof = head_usb.for_completed(target, reply)
        else:
            assert not hasattr(query, "nx_target")
        query.reply(reply)
        link.now += 11
        p._update_controls()
    assert len(calls) == 4 and set(p.nx_usb) == head_usb.CHECKS
    for key in head_usb.CHECKS:
        assert p._view(key, p.shown_reports()).label == "通过"
        p.select.setCurrentIndex(p.select.findData(key))
        assert "NX USB" in p.raw_details.toPlainText()


def test_same_dof_model_switch_cannot_turn_a_main_only_pass_into_nx_proof(tmp_path, monkeypatch):
    fake_adb(monkeypatch)
    rows = inputs()
    rows["RP011"]["details"]["devices"].extend(head_usb.parse(RAW.replace(b"\0", b"").decode()))
    rows["RP012"].update(result="pass", details={"hubs": [dict(device="3-1", speed_mbps="5000")]})
    with closing(FactoryStore(tmp_path / "store")) as store:
        def verdicts():
            return {row["verdict"] for row in store.report_rows(SN) if row["source_id"] in rows}

        store.set_model_dof(SN, 28, interactive_head=False)
        store.save_board_snapshot(SN, ROBOT, "ros2", rows, batch_id=str(uuid4()))
        assert verdicts() == {"通过"}
        store.set_model_dof(SN, 28, interactive_head=True)
        assert verdicts() == {"待复核"}
        batch = str(uuid4())
        rows = inputs()
        store.save_board_snapshot(SN, ROBOT, "ros2", rows, batch_id=batch, nx_usb=make_proof(rows, batch))
        assert verdicts() == {"通过"}
        store.set_model_dof(SN, 28, interactive_head=False)
        assert verdicts() == {"待复核"}


def test_native_worker_keeps_nx_evidence_outside_the_original_response(monkeypatch):
    from rp1_monitor.desktop_operations import OperationWorker

    calls = fake_adb(monkeypatch)
    row = inputs()["RP012"]
    job = dict(job_id="fixture", plugin_id="RP012", state="completed", report_id=row["report_id"])
    original = dict(robot_id=ROBOT, source_kind="ros2", enabled=True, job=job, checks=[dict(id="RP012", latest=row)])

    def status(request):
        assert request.method == "GET" and request.url.path == "/api/v1/board-diagnostics"
        return httpx.Response(200, json=original)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **opts: client(transport=httpx.MockTransport(status), **opts))
    for use_head in (False, True):
        worker = OperationWorker("http://127.0.0.1:9503", "board_status")
        if use_head:
            worker.nx_target = dict(sn=SN, batch_id=str(uuid4()), check="RP012", robot_id=ROBOT, job_id="fixture")
        replies = []
        worker.done.connect(replies.append)
        worker.run()
        assert replies == [original]
        if use_head:
            assert len(head_usb.inventory(worker.nx_proof, "RP012", row)) == 2 and len(calls) == 2
        else:
            assert worker.nx_proof is None and not calls
