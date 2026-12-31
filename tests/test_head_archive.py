"""Temporary RK3588 homes and simulated controls. No external service or robot."""
import json
import stat
import time
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from gamepad_fixtures import failing_pad, passing_pad, quick_pad
from test_head_function_wifi import BOARDS, WIFI_BAD, WIFI_OK
from test_interactive_head import VERSIONS, _passing_links, passing_av
from test_ledger_sync import CONTEXT, SN, Robot, install, sync_desk
from test_ledger_sync import desks as desks
from test_robot_factory_latest import RobotChannel

from rp1_monitor import collector_runtime as runtime
from rp1_monitor import head_archive, head_sync, interactive_head, ledger_sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.robot_result_sync import is_pending, synchronize

ROBOT = CONTEXT["robot_id"]
CYCLE = SN + "#1"


def save(store, pad):
    store.set_model_dof(SN, 28, interactive_head=True)
    return interactive_head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, pad)


def test_records_survive_reconnect_reimage_and_out_of_order_retests(tmp_path, monkeypatch, desks):
    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    uid = save(first, quick_pad())
    interactive_head.save_results(first, SN, ROBOT, CYCLE, uid, {"quick": "av_only"}, "simulated")
    interactive_head.save_versions(first, SN, ROBOT, CYCLE, VERSIONS, pings=_passing_links())
    original = interactive_head.current(first, SN)
    assert "待同步" in head_sync.archive_status(first, SN) and is_pending(first, SN)
    status = sync_desk(first, robot)["ledger"]
    assert status["head_count"] == 3 and status["head_imported"] == 0
    assert "已确认 3 条" in head_sync.archive_status(first, SN) and not is_pending(first, SN)
    path, = (robot.home / runtime._LATEST_DIRECTORY).glob("*.head.json")
    raw = path.read_bytes()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert next(r for r in json.loads(raw) if r["id"] == uid)["gamepad_result"] == {"mode": "quick", "verdict": "pass"}
    assert sync_desk(first, robot)["ledger"]["head_count"] == 3 and path.read_bytes() == raw
    assert sync_desk(second, robot)["ledger"]["head_imported"] == 3
    assert interactive_head.current(second, SN) == original
    assert second.model_label(SN) == "28轴＋交互头"
    old = save(first, passing_pad())
    new = save(second, quick_pad(wrong=True))
    assert sync_desk(second, robot)["ledger"]["head_count"] == 4
    assert sync_desk(first, robot)["ledger"]["head_count"] == 5
    sync_desk(second, robot)
    for store in desks:
        snapshot = interactive_head.current(store, SN)
        result = snapshot["checks"]["gamepad"]
        assert result["result"] == "fail" and result["capture_id"] == new
        assert old in [r["id"] for r in snapshot["history"]]
        assert len(snapshot["history"]) == 5
        assert not any(e["row_key"] == "SYS-016" for e in ledger_sync.local_events(store, SN))
    robot.reimage(keep_collector=True)
    sync_desk(second, robot)
    with closing(FactoryStore(tmp_path / "clean")) as third:
        assert sync_desk(third, robot)["ledger"]["head_imported"] == 5
        assert interactive_head.current(third, SN) == snapshot
        assert "已确认 5 条" in head_sync.archive_status(third, SN)


def test_av_confirmation_axes_and_wifi_roundtrip_independently(tmp_path, monkeypatch, desks):
    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    first.set_model_dof(SN, 28, interactive_head=True)
    interactive_head.save_measurement(first, SN, ROBOT, CYCLE, BOARDS, "head_wifi", WIFI_OK)
    uid = interactive_head.save_measurement(first, SN, ROBOT, CYCLE, BOARDS, "av", passing_av())
    interactive_head.save_results(first, SN, ROBOT, CYCLE, uid, {"av_observation": "pass"})
    interactive_head.save_results(first, SN, ROBOT, CYCLE, uid, {"yaw": "pass", "pitch": "fail"})
    assert sync_desk(first, robot)["ledger"]["head_count"] == 4
    assert sync_desk(second, robot)["ledger"]["head_imported"] == 4
    snapshot = interactive_head.current(second, SN)
    assert snapshot == interactive_head.current(first, SN)
    assert snapshot["checks"]["quick"]["result"] == "pass"
    assert snapshot["checks"]["pitch"]["result"] == "fail"
    # A newer failure and a new, not yet confirmed run must survive a stale desk upload.
    interactive_head.save_measurement(second, SN, ROBOT, CYCLE, BOARDS, "head_wifi", WIFI_BAD)
    latest = interactive_head.save_measurement(second, SN, ROBOT, CYCLE, BOARDS, "av", passing_av())
    sync_desk(second, robot)
    assert sync_desk(first, robot)["ledger"]["head_imported"] == 2
    assert sync_desk(first, robot)["ledger"]["head_imported"] == 0
    assert sync_desk(second, robot)["ledger"]["head_count"] == 6
    for desk in desks:
        current = interactive_head.current(desk, SN)["checks"]
        assert current["head_wifi"]["result"] == "fail"
        assert current["quick"]["result"] == "pending" and current["quick"]["capture_id"] == latest
        assert current["yaw"]["result"] == "pass" and current["pitch"]["result"] == "fail"


@pytest.mark.parametrize("fault", ["old", "wrong_sn", "wrong_robot", "wrong_archive", "missing", "lost", "altered"])
def test_unconfirmed_head_alone_remains_pending_and_does_not_block_body(desks, tmp_path, monkeypatch, fault):
    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    save(first, failing_pad())
    first.save_estop_pairing(SN, "pass")

    def unreliable(context, body):
        reply = robot.exchange(context, body)
        if fault == "old":
            reply.pop("has_interactive_head", None)
        if body["op"] == "interactive_head":
            if fault in ("wrong_sn", "wrong_robot", "wrong_archive"):
                field = {"wrong_sn": "sn", "wrong_robot": "robot_id", "wrong_archive": "archive_id"}[fault]
                reply[field] = "WRONG"
            if fault == "missing":
                reply["events"] = []
            if fault == "lost":
                raise TimeoutError()
            if fault == "altered":
                reply["events"][0]["gamepad_result"]["verdict"] = "pass"
        return reply

    value = sync_desk(first, robot, unreliable)
    assert "诊断编号" in value["ledger"]["head_issue"]
    assert "SYS-012" in {x["row_key"] for x in value["entries"]}
    assert "待同步" in head_sync.archive_status(first, SN) and is_pending(first, SN)
    assert len(interactive_head.current(first, SN)["history"]) == 1
    assert sync_desk(first, robot)["ledger"]["head_count"] == 1
    assert not is_pending(first, SN)
    assert sync_desk(second, robot)["ledger"]["head_imported"] == 1
    assert interactive_head.current(second, SN)["checks"]["gamepad"]["result"] == "fail"


def test_robot_verifies_sn_archive_contents_and_same_id_conflicts(tmp_path, monkeypatch, desks):
    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    uid = save(first, quick_pad())
    interactive_head.save_results(first, SN, ROBOT, CYCLE, uid, {"quick": "pass"})
    state = sync_desk(first, robot)["ledger"]
    body = dict(op="interactive_head", sn=SN, expected_archive_id=state["archive_id"], events=[])
    saved = robot.exchange(CONTEXT, body)["events"]
    row = next(r for r in saved if r["id"] == uid)
    manual = next(r for r in saved if r["id"] != uid)
    for key, value in [("expected_archive_id", "another"), ("sn", "wrong")]:
        with pytest.raises(ValueError):
            robot.exchange(CONTEXT, {**body, key: value})
    for field, broken in (("robot_id", "OTHER"), ("cycle_id", "OTHER#1"), ("sn", "OTHER"),
                          ("payload", dict(row["payload"], password="SIMULATED")),
                          ("gamepad_result", {"mode": "full", "verdict": "pass"}),
                          ("payload", dict(row["payload"], station="other"))):
        item = deepcopy(row)
        item[field] = broken
        item["sha256"] = head_archive._digest({k: v for k, v in item.items() if k != "sha256"})
        with pytest.raises(ValueError):
            robot.exchange(CONTEXT, dict(body, events=[item]))
    with pytest.raises(ValueError):
        head_archive.merge(SN, ROBOT, [manual])
    assert robot.exchange(CONTEXT, body)["events"] == saved
    second.set_model_dof(SN, 24)
    assert "head_issue" in sync_desk(second, robot)["ledger"]
    assert second.model_label(SN) == "24轴" and not interactive_head.current(second, SN)["history"]
    install(robot.home, "OTHER")
    with pytest.raises(ValueError):
        robot.exchange(CONTEXT, body)


def test_auth_station_embedded_runtime_and_empty_station_restore(tmp_path, monkeypatch, desks):
    from fastapi.testclient import TestClient

    from rp1_monitor.deploy_policy import station_headers
    from rp1_monitor.factory_client import FactoryClient
    from rp1_monitor.station import StationConnection, create_station_app

    first, _ = desks
    home = tmp_path / "isolated-home"
    install(home)
    relay = "http://127.0.0.1:12345"
    identity = dict(robot_id=ROBOT, source_kind="ros2")
    monkeypatch.setattr(FactoryClient, "probe", lambda self: identity.copy())
    app = create_station_app(tmp_path / "station")
    transport = SimpleNamespace(is_active=lambda: True, open_session=lambda timeout: RobotChannel(home))
    tunnel = SimpleNamespace(url=relay, transport=transport)
    app.state.station.connections[ROBOT] = StationConnection(
        tunnel, identity, "tech@mock-robot", ("mock-robot", 22, 8891), relay_url=relay)
    context = dict(CONTEXT, relay_url=relay, station_url="http://127.0.0.1:18980",
                   station_token_file=tmp_path / "station" / "viewer-token.txt", connected=True)
    headers = station_headers(context)
    client = TestClient(app, base_url=context["station_url"])

    def post(path, body):
        response = client.post("/api/v1/station/" + path, headers=headers,
                               json=dict(body, robot_id=ROBOT, relay_url=relay))
        assert response.status_code == 200, response.text
        return response.json()

    def sync(store):
        result, _ = synchronize(store, context, exchange=lambda _, **data: post("factory-latest", data),
                                ledger_exchange=lambda _, data: post("factory-ledger", data))
        return result["ledger"]

    save(first, passing_pad())
    save(first, quick_pad(wrong=True))
    assert sync(first)["head_count"] == 2
    assert "已确认 2 条" in head_sync.archive_status(first, SN)
    with closing(FactoryStore(tmp_path / "new")) as fresh:
        assert sync(fresh)["head_imported"] == 2
        assert fresh.model_label(SN) == "28轴＋交互头"
        assert interactive_head.current(fresh, SN) == interactive_head.current(first, SN)
    unauthorized = client.post("/api/v1/station/factory-ledger", json=dict(
        robot_id=ROBOT, relay_url=relay, op="interactive_head", sn=SN))
    assert unauthorized.status_code in (401, 403)


def test_head_page_updates_after_background_ack_and_restores_on_new_pc(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from rp1_monitor import desktop_robot_results
    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    robot = Robot(tmp_path / "robot", monkeypatch)
    relay = "http://127.0.0.1:12345"
    ctx = dict(CONTEXT, connected=True, relay_url=relay, station_url="http://127.0.0.1:18980",
               station_token_file=tmp_path / "mock-only")

    def do_sync(store, context):
        def latest(_, **request):
            return runtime.main(dict(request, action="factory-latest", robot_id=ROBOT), _home=robot.home)
        return synchronize(store, context, exchange=latest, ledger_exchange=robot.exchange)

    def poll(panel):
        panel.set_frame(dict(CONTEXT, source_kind="ros2", stream_id="simulated-test"))
        panel.robot_results.poll()
        end = time.monotonic() + 5
        while panel.robot_results.worker and time.monotonic() < end:
            app.processEvents()
            time.sleep(.01)
        assert panel.robot_results.worker is None and panel.sn == SN

    monkeypatch.setattr(desktop_robot_results, "synchronize", do_sync)
    for desk in ("pc1", "pc2"):
        panel = FactoryPanel(lambda: relay, tmp_path / desk, lambda: ctx)
        try:
            if desk == "pc1":
                save(panel.store, quick_pad())
                panel.activate_sn(SN)
                assert "待同步" in panel.workbench.head_page.archive_label.text()
            poll(panel)
            assert panel.model.currentIndex() == panel.head_model_index
            page = panel.workbench.head_page
            assert page.last["gamepad"].text() == "通过"
            assert "已确认 1 条" in page.archive_label.text()
            assert "RK3588 已确认交互头记录 1 条" in panel.robot_results.status.text()
            if desk == "pc2":
                interactive_head.save_gamepad(panel.store, SN, ROBOT, CYCLE, VERSIONS, quick_pad(wrong=True))
                page.refresh()
                assert "待同步" in page.archive_label.text()
                poll(panel)
                assert "已确认 2 条" in page.archive_label.text()
                assert page.last["gamepad"].text() == "不通过"
        finally:
            panel.shutdown()
            panel.deleteLater()
            app.processEvents()


def test_multi_batch_retry_deduplicates_and_keeps_each_cycle_separate(tmp_path, monkeypatch, desks):
    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    uid = save(first, quick_pad())
    with first.db:
        first.db.executemany(
            "INSERT INTO interactive_head_records SELECT ?,sn,cycle_id,robot_id,observed_at,payload "
            "FROM interactive_head_records WHERE id=?", [(str(uuid4()), uid) for _ in range(255)])
    latest = interactive_head.current(first, SN)["capture"]
    interactive_head.save_results(first, SN, ROBOT, CYCLE, latest["id"], {"quick": "av_only"})
    batches = []

    def interrupted(ctx, request):
        if request["op"] == "interactive_head" and request["events"]:
            batches.append(len(request["events"]))
            if len(batches) == 2:
                raise ConnectionError("simulated disconnect")
        return robot.exchange(ctx, request)

    assert "head_issue" in sync_desk(first, robot, interrupted)["ledger"]
    assert is_pending(first, SN) and batches == [256, 1]
    assert sync_desk(first, robot, interrupted)["ledger"]["head_count"] == 257
    assert batches == [256, 1, 1] and not is_pending(first, SN)
    assert sync_desk(second, robot)["ledger"]["head_imported"] == 257
    assert interactive_head.current(second, SN)["checks"]["quick"]["result"] == "av_only"
    ledger_sync.remember_cycle(second, SN, SN + "#2", "OPEN")
    assert interactive_head.current(second, SN)["checks"] == {}
    interactive_head.save_gamepad(second, SN, ROBOT, SN + "#2", VERSIONS, quick_pad(wrong=True))
    assert sync_desk(second, robot)["ledger"]["head_count"] == 258
    assert sync_desk(first, robot)["ledger"]["head_imported"] == 1
    assert interactive_head.current(first, SN)["checks"]["gamepad"]["result"] == "pass"
    assert interactive_head.current(second, SN)["checks"]["gamepad"]["result"] == "fail"
