"""Local synthetic tests, no devices or network."""

from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from rp1_monitor.factory_store import FactoryStore


def test_retry_receipt_after_write_failure_never_repeats_action(tmp_path, monkeypatch):
    receipt = tmp_path / "receipt.json"
    receipt.write_text('{"source":"isolated"}')
    with closing(FactoryStore(tmp_path / "local")) as store:
        store.set_model_dof("S01", 24)
        store.save_result("S01", 1, "incomplete", "x" * 10000)

        def fail(*args, **kwargs):
            raise OSError("mock disk full")

        with monkeypatch.context() as local:
            local.setattr(store, "save_result", fail)
            with pytest.raises(OSError):
                store.attach_motor_receipt("S01", receipt, note="校验完成")
        assert store.db.execute("select count(*) from attachments").fetchone()[0] == 0
        for _ in range(2):
            store.attach_motor_receipt("S01", receipt, note="校验完成")
        current = store.results("S01")[0]["latest"]
        assert current["maintenance_note"] == "校验完成"
        assert current["notes"] == "x" * 10000 and len(current["attachment_ids"]) == 1
        assert store.db.execute("select count(*) from results").fetchone()[0] == 2
        assert store.db.execute("select count(*) from attachments").fetchone()[0] == 1


def test_sn_list_never_reads_history(tmp_path, monkeypatch):
    with closing(FactoryStore(tmp_path)) as store:
        for sn in ("R-9", "R-1"):
            store.set_model_dof(sn, 24)
        monkeypatch.setattr(store, "results", lambda sn: pytest.fail("unnecessary history read"))
        assert sorted(store.sample_ids()) == ["R-1", "R-9"]


def test_coalesce_and_reject_identity_mix():
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.desktop import Reader

    app = QApplication.instance() or QApplication([])
    reader = Reader("offline")
    frames = []
    reader.frame_received.connect(frames.append)
    for i in range(600):
        reader._offer_preview({"robot_id": "A", "serial": i})
    app.processEvents()
    assert frames == [{"robot_id": "A", "serial": 599}]
    reader._offer_preview({"robot_id": "A"})
    reader._offer_preview({"robot_id": "B"})
    app.processEvents()
    assert frames[-1] == {}
    reader._offer_preview({"robot_id": "B"})
    app.processEvents()
    assert frames[-1]["robot_id"] == "B"


def test_idle_archives_keep_roster_without_sampling_threads(tmp_path):
    from rp1_monitor.fleet_recordings import FleetRecorder
    from rp1_monitor.recordings import Recorder

    engine = create_engine("sqlite://")
    store = SimpleNamespace(engine=engine)
    try:
        for i in range(8):
            with closing(
                Recorder(store, tmp_path / "recording-robots" / f"R{i}.sqlite", lambda: None)
            ):
                pass
        with closing(FleetRecorder(store, tmp_path, lambda identity: None, lambda: [])) as fleet:
            assert len(fleet._all) == 1
            assert len(fleet.context()["robots"]) == 8
    finally:
        engine.dispose()


def test_capture_health_first_failure_and_recovery(caplog):
    from rp1_monitor.logging_setup import JsonRedactingFormatter
    from rp1_monitor.recording_health import RecordingHealth

    diag = RecordingHealth()
    diag.succeeded("capture")
    for _ in range(5):
        try:
            raise OSError("sensitive needle")
        except OSError as error:
            diag.failed("capture", "fake-session", error)
    state = diag.snapshot()["capture"]
    assert state["consecutive"] == 5 and state["last_success"]
    logged = [r for r in caplog.records if r.name == "rp1.recording"]
    assert len(logged) == 1
    text = JsonRedactingFormatter("desktop").format(logged[0])
    assert state["incident"] in text and "sensitive needle" not in text and "OSError" in text
    diag.succeeded("capture")
    updated = diag.snapshot()["capture"]
    assert (
        updated["recovered"] and updated["consecutive"] == 0 and updated["first"] == state["first"]
    )
