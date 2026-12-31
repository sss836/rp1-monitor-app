"""Exercise the shipped ARM64 observer's Python code, real SQLite and both APIs offline."""

import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rp1_monitor.factory_client import FactoryClient, FactoryClientError
from rp1_monitor.factory_codec import decode_payload
from rp1_monitor.factory_proxy import register_factory_proxy_routes
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.motion_sync import MotionSync

SN = "SIM-MOTION-SAMPLE"
ID = {"robot_id": "SIM-UNIT", "source_kind": "simulated"}


@pytest.fixture
def system(tmp_path, monkeypatch):
    bundle = Path(__file__).parents[1] / "src/rp1_monitor/data/collector-bundle.zip"
    with zipfile.ZipFile(bundle) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        wheel, = [path for path in manifest["files"] if "rp1_monitor_robot-" in path]
        content = archive.read(wheel)
        assert hashlib.sha256(content).hexdigest() == manifest["files"][wheel]
        with zipfile.ZipFile(io.BytesIO(content)) as package:
            package.extractall(tmp_path / "observer")
    monkeypatch.syspath_prepend(str(tmp_path / "observer"))
    from rp1_robot.factory_segment_api import register_factory_segment_routes
    from rp1_robot.factory_segments import FactorySegmentRecorder

    def sample():
        return {**ID, "values": {"battery.soc": 76, "joint.0.position": 1.25},
                "ages_ms": {"joint.0.position": 0, "battery.soc": 0}}

    observer = FactorySegmentRecorder(tmp_path / "robot", ID["robot_id"], ID["source_kind"],
                                       sample, key_data=True, reserve_bytes=0)
    robot = FastAPI()
    relay = FastAPI()
    for app in (robot, relay):
        app.get("/api/v1/state")(lambda: ID)
    register_factory_segment_routes(robot, observer)

    def client(app):
        value = FactoryClient("http://127.0.0.1")
        value._client = lambda: TestClient(app, base_url="http://127.0.0.1")
        return value

    def check(robot_id, source_kind):
        assert (robot_id, source_kind) == tuple(ID.values())

    runtime = SimpleNamespace(collector_url="http://127.0.0.1", check_identity=check,
                              settings=SimpleNamespace(state_dir=tmp_path))
    register_factory_proxy_routes(relay, runtime, client_factory=lambda _: client(robot))
    store = FactoryStore(tmp_path / "pc")
    try:
        yield observer, client(relay), store
    finally:
        observer.close()
        store.close()


def begin(client, mode="walking"):
    return client.start(dict(segment_id=str(uuid4()), sn=SN, test_type=mode, **ID))


def capture(observer, start, count):
    for second in range(start, start + count):
        observer.capture(monotonic=observer._started_monotonic + second + .1)


@pytest.mark.parametrize("mode", ["standing", "walking", "running", "stunt"])
def test_incremental_resume_and_verified_archive(system, mode):
    robot, client, store = system
    sync = MotionSync(store)
    row = begin(client, mode)
    key = row["segment_id"]
    capture(robot, 0, 2)
    robot.record_event({"source": "simulated", "message": "marker"})
    status, saved = sync.poll(client, client.list_segments(), SN)
    assert "已同步" in status and saved is None
    assert not store.list_segments(SN)
    with sync.database() as db:
        assert sync.offsets(db, key) == dict(motion=2, health=2, events=1)
        raw = db.execute("SELECT payload FROM points WHERE channel='motion' AND seq=1").fetchone()[0]
        payload = decode_payload(raw)
        assert payload["values"]["joint.0.position"] == 1.25
        assert payload["values"]["imu.quaternion.w"] is None
        assert payload["source_kind"] == "simulated"
    # No PC during this interval, then restart with a backlog larger than one page.
    capture(robot, 2, 130)
    sync = MotionSync(store)
    assert "正在补传" in sync.poll(client, client.list_segments(), SN)[0]
    assert "已同步" in sync.poll(client, client.list_segments(), SN)[0]
    sync.poll(client, client.list_segments(), SN)
    with sync.database() as db:
        assert sync.offsets(db, key) == dict(motion=132, health=132, events=1)
        assert db.execute("SELECT COUNT(*) FROM points").fetchone() == (265,)
    capture(robot, 132, 1)
    final = client.seal(key)
    # Simulate losing the seal response. Polling cannot seal a replacement run.
    replacement = begin(client, mode)
    assert MotionSync(store).poll(client, client.list_segments(), SN)[1] is None
    assert robot.active["segment_id"] == replacement["segment_id"]
    robot.seal(replacement["segment_id"])
    _, saved = MotionSync(store).poll(client, client.list_segments(), SN)
    assert saved["segment_id"] == key
    assert saved["sha256"] == hashlib.sha256(robot.data_path(key).read_bytes()).hexdigest()
    assert saved["sample_counts"] == final["sample_counts"] == dict(motion=133, health=133)
    assert (store.packages / key / "segment.sqlite").read_bytes() == robot.data_path(key).read_bytes()
    assert robot.active is None
    assert list(sync.pending()) == [replacement["segment_id"]]
    assert len(store.list_segments(SN)) == 1
    assert sync.poll(client, client.list_segments(), SN)[1]["segment_id"] == replacement["segment_id"]
    assert sync.poll(client, client.list_segments(), SN)[1] is None


def test_atomic_batch_rejects_gaps_wrong_sn_source_and_corruption(system, monkeypatch):
    robot, client, store = system
    sync = MotionSync(store)
    row = begin(client)
    sync.watch(row)
    capture(robot, 0, 2)
    original = client.live_page
    for issue in ("source_kind", "sn", "test_type", "sequence", "corrupt"):
        def bad(key, offsets):
            page = original(key, offsets)
            if issue == "sequence":
                page["rows"][-1][1] += 1
            elif issue == "corrupt":
                page["rows"][-1][-1] = "%%%%"
            else:
                page["info"][issue] = "other"
            return page
        monkeypatch.setattr(client, "live_page", bad)
        with pytest.raises(ValueError):
            sync.copy_page(client, row)
        with sync.database() as db:
            assert db.execute("SELECT COUNT(*) FROM points").fetchone() == (0,)
    assert sync.poll(client, client.list_segments(), "OTHER") == ("", None)
    assert not store.list_segments(SN)
    with pytest.raises(ValueError):
        sync.watch({**row, "sn": "OTHER"})


def test_legacy_observer_and_failed_download_retry(system, monkeypatch):
    robot, client, store = system
    sync = MotionSync(store)
    row = begin(client)
    capture(robot, 0, 3)

    def unsupported(*args, **kwargs):
        raise FactoryClientError("legacy", 404)

    monkeypatch.setattr(client, "live_page", unsupported)
    assert "仅机器人记录" in sync.poll(client, client.list_segments(), SN)[0]
    end = client.seal(row["segment_id"])
    with monkeypatch.context() as context:
        context.setattr(client, "import_segment", unsupported)
        with pytest.raises(FactoryClientError):
            sync.finish(client, end)
    assert sync.pending() and not store.list_segments(SN)
    assert sync.poll(client, client.list_segments(), SN)[1]["sample_counts"]["health"] == 3
    assert not sync.pending()
    assert store.list_segments(SN)[0]["sn"] == SN


def test_native_buttons_sync_off_page_and_save_after_disconnect(system, tmp_path, monkeypatch):
    import time

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox

    from rp1_monitor.desktop_factory import FactoryPanel

    robot, client, _ = system
    app = QApplication.instance() or QApplication([])
    # A lazily imported reviewer must never retain this test's robot identity.
    # Patch only the HTTP transport; pytest restores it on the shared class.
    monkeypatch.setattr(FactoryClient, "_client", lambda self: client._client())
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    panel = FactoryPanel(lambda: client.url, directory=tmp_path / "desktop")
    panel.store.set_model_dof(SN, 24)
    panel.activate_sn(SN)
    panel.workbench.select_case("SYS-010")
    panel.test_type.setCurrentIndex(panel.test_type.findData("running"))
    panel.show()

    def wait(predicate):
        limit = time.monotonic() + 9
        while time.monotonic() < limit:
            app.processEvents()
            if predicate():
                return
            time.sleep(.01)
        pytest.fail(panel.notice.text() + " / " + panel.motion_sync_label.text())

    preview = QTimer(panel)
    preview.timeout.connect(lambda: panel.set_frame(dict(**ID, upload=dict(collector_connected=True))))
    preview.start(200)
    try:
        wait(panel.start_button.isEnabled)
        panel.start_button.click()
        wait(lambda: not panel.busy and panel.read_button.isEnabled())
        assert robot.active["test_type"] == "running"
        key = robot.active["segment_id"]
        capture(robot, 0, 2)
        wait(lambda: "运动 2/2" in panel.motion_sync_label.text())
        panel.hide()
        capture(robot, 2, 1)
        wait(lambda: "运动 3/3" in panel.motion_sync_label.text())
        preview.stop()
        panel.mark_disconnected()
        capture(robot, 3, 4)
        assert "暂停" in panel.motion_sync_label.text()
        assert not panel.read_button.isEnabled()
        assert not panel.store.list_segments(SN)
        preview.start()
        panel.show()
        wait(lambda: "运动 7/7" in panel.motion_sync_label.text())
        assert panel.read_button.text() == "结束记录"
        panel.read_button.click()
        wait(lambda: not panel.busy and bool(panel.local_rows))
        assert robot.active is None
        assert len(panel.local_rows) == 1
        assert panel.local_rows[0]["segment_id"] == key
        assert panel.local_rows[0]["sample_counts"]["motion"] == 7
        assert not panel.store.results(SN)[3]["completed"]
        assert not panel.motion_sync.pending()
    finally:
        preview.stop()
        wait(panel.shutdown)
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_interrupted_record_never_counts_as_success_and_bad_archive_stays_pending(system, monkeypatch):
    robot, client, store = system
    sync = MotionSync(store)
    row = begin(client, "walking")
    capture(robot, 0, 3)
    sync.poll(client, client.list_segments(), SN)
    with robot.lock:
        ended = robot._finish("interrupted", "simulated_disconnect")
    original = client.stage_segment

    def tamper(*args, **kwargs):
        manifest, path = original(*args, **kwargs)
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        return manifest, path

    with monkeypatch.context() as context:
        context.setattr(client, "stage_segment", tamper)
        with pytest.raises(ValueError):
            sync.finish(client, ended)
    assert row["segment_id"] in sync.pending()
    assert store.list_segments(SN) == []
    _, saved = MotionSync(store).poll(client, client.list_segments(), SN)
    assert saved["state"] == "interrupted"
    assert saved["fault"] == "simulated_disconnect"
    assert not store.results(SN)[3]["completed"]
    assert not sync.pending()


def test_relay_without_live_api_is_probed_once_per_recording(system, monkeypatch):
    robot, client, store = system
    sync = MotionSync(store)
    attempts = []

    def unsupported(key, offsets):
        attempts.append(key)
        raise FactoryClientError("legacy", 404)

    monkeypatch.setattr(client, "live_page", unsupported)
    for count in (1, 2):
        row = begin(client)
        capture(robot, 0, 1)
        for _ in range(3):
            assert "仅机器人记录" in sync.poll(client, client.list_segments(), SN)[0]
        assert len(attempts) == count and attempts[-1] == row["segment_id"]
        saved = sync.finish(client, client.seal(row["segment_id"]))
        assert saved["sample_counts"]["motion"] == 1


def test_cache_failure_keeps_seal_and_verified_original_available(system, monkeypatch):
    import sqlite3

    from rp1_monitor.desktop_factory import FactoryPanel

    robot, client, store = system
    sync = MotionSync(store)
    row = begin(client)
    capture(robot, 0, 2)

    def broken():
        raise sqlite3.OperationalError("simulated cache write failure")

    monkeypatch.setattr(sync, "database", broken)
    panel = SimpleNamespace(motion_sync=sync, store=store)
    saved, _ = FactoryPanel._download_segment(panel, client, row, True)
    assert "诊断编号" in saved["cache_notice"]
    assert not robot.active and len(store.list_segments(SN)) == 1
    assert (store.packages / row["segment_id"] / "segment.sqlite").read_bytes() == robot.data_path(row["segment_id"]).read_bytes()
    assert "cache_notice" not in store.list_segments(SN)[0]
    assert not store.results(SN)[3]["completed"]


def test_conflicting_cached_identity_still_blocks_seal(system):
    from rp1_monitor.desktop_factory import FactoryPanel, SegmentImportError

    robot, client, store = system
    row = begin(client)
    sync = MotionSync(store)
    sync.watch(dict(row, sn="ANOTHER-SAMPLE"))
    with pytest.raises(SegmentImportError, match="不一致"):
        FactoryPanel._download_segment(SimpleNamespace(motion_sync=sync, store=store), client, row, True)
    assert robot.active["segment_id"] == row["segment_id"]
    assert not store.list_segments(SN)

@pytest.mark.parametrize("mode", ["standing", "walking", "running", "stunt"])
def test_history_import_through_observer_and_relay(system, mode):
    from rp1_monitor import motion_history

    observer, client, store = system
    store.set_model_dof(SN, 24)
    uid = begin(client, mode)["segment_id"]
    capture(observer, 0, 3)
    args = dict(robot=client, target=tuple(ID.values()))
    assert not motion_history.refresh(store, SN, sync=True, **args).items
    client.seal(uid)
    preview = motion_history.refresh(store, SN, **args)
    assert preview.visible(mode)[0].copies == {"robot"}
    assert not store.list_segments(SN)
    result = motion_history.refresh(store, SN, sync=True, **args)
    assert result.restored["robot"] == 1 and not result.failed, result.failed
    assert result.items[uid].copies == {"local", "robot"}
    assert not motion_history.refresh(store, SN, sync=True, **args).restored["robot"]
    local = motion_history.refresh(store, SN)
    assert local.visible(mode)[0].uid == uid
    assert local.visible(mode)[0].local
