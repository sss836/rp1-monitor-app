from pathlib import Path
from urllib.request import urlopen

import pytest
from fakes.fake_mfg_backend import ARCHIVES, add_evidence_routes, fake_mfg_backend, run_fake

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService


def submit_input(store, tmp_path):
    store.save_report_edits("", [], "SYNTHETIC-PC")
    store.set_model_dof("SYNTHETIC-SN", 24)
    path = store.export_result_summary("SYNTHETIC-SN", tmp_path / "exports")
    return {"path": str(path), "robot_id": "SYNTHETIC", "source_id": "SYNTHETIC-PC", "source_kind": "real",
            "verified": True, "completed": True, "reason": "合成契约输入，仅测试回执"}


@pytest.mark.parametrize("drop_evidence_reply", [False, True])
def test_freeze_retry_version_and_route(tmp_path, monkeypatch, drop_evidence_reply):
    app = fake_mfg_backend()
    add_evidence_routes(app)
    app.state.drop_evidence_reply = drop_evidence_reply

    @app.get("/api/v1/hmi/updates/latest")
    def latest():
        return {"data": {"release": None, "available": False, "upload_allowed": True, "min_supported_version": None}}

    app.state.plans["SYNTHETIC-SN"] = {"in_plan": True, "sn": "SYNTHETIC-SN", "model": "24轴",
                                        "work_order": {"order_no": "SYNTHETIC-WO"}}
    def open_browser(url):
        with urlopen(url, timeout=3) as reply:
            return reply.status == 200

    monkeypatch.setattr("webbrowser.open", open_browser)
    store = FactoryStore(tmp_path / "factory")
    svc = NativePlatformService(tmp_path / "station-platform", factory_directory=store.directory)
    try:
        with run_fake(app) as url:
            svc.operation("configure", {"url": url, "allow_http": True, "system": "MFG"})
            svc.operation("desktop_login", {"source_id": "SYNTHETIC-PC"})
            sample = "SYNTHETIC-SN"
            request = {"sn": sample, "model": "24轴"}
            plan = svc.operation("sn_plan", request)["plan"]
            svc.operation("sn_plan_confirm", {**request, "plan": plan})
            params = submit_input(store, tmp_path)
            store.set_sn_domain(sample, "RD", "fixture")
            with pytest.raises(NativePlatformError, match="sn_domain_mismatch"):
                svc.operation("factory_submit", params)
            store.set_sn_domain(sample, "MFG", "fixture")
            with pytest.raises(NativePlatformError, match="simulated_not_accepted"):
                svc.operation("factory_submit", {**params, "source_kind": "simulated"})
            app.state.failures[ARCHIVES] = (426, "upload_version_too_old")
            with pytest.raises(NativePlatformError, match="upload_version_too_old"):
                svc.operation("factory_submit", params)
            task = svc.operation("tasks")["items"][0]
            assert task["status"] == "upgrade_required"
            assert len(list((svc.state_dir / "mfg").glob("*/factory/*/*/outbox.sqlite"))) == 1
            del app.state.failures[ARCHIVES]
            # The policy may require an upgrade between queuing the original
            # trace and sending it. Evidence still represents the original export.
            monkeypatch.setattr("rp1_monitor.factory_traceability.__version__", "9.9.9+20261231.1")
            with pytest.raises(NativePlatformError, match="upload_version_too_old"):
                svc.operation("retry", {"task_id": task["task_id"]})
            svc.update_cache = tmp_path / "update-cache"
            svc.operation("update_check")
            svc.operation("retry", {"task_id": task["task_id"]})
            assert store.sn_domain(sample)["locked"]
            assert len(app.state.archives) == 1
            assert any(path.endswith("/trace") for _, path, _ in app.state.calls)
            assert svc.operation("tasks")["items"][0]["status"] == "sent"
            import sqlite3
            if drop_evidence_reply:
                with sqlite3.connect(store.directory / "upload-ledger.sqlite") as db:
                    assert db.execute("SELECT status,review_state,last_error FROM upload_ledger").fetchone() == (
                        "evidence_uploading", "pending_review", "network_error")
                before = list(app.state.offsets)
                svc.operation("local_reviews")
                with sqlite3.connect(store.directory / "upload-ledger.sqlite") as db:
                    assert db.execute("SELECT last_error FROM upload_ledger").fetchone() == ("network_error",)
                old_client = svc.client
                svc.client = None
                svc.close()
                svc = NativePlatformService(tmp_path / "station-platform", factory_directory=store.directory)
                svc.client = old_client
                assert svc.operation("retry_evidence", {"sn": sample})["evidence_status"] == "evidence_ready"
                assert app.state.offsets == before
                assert len(app.state.archives) == 1
            with sqlite3.connect(store.directory / "upload-ledger.sqlite") as db:
                assert db.execute("SELECT status FROM upload_ledger WHERE sn=?", (sample,)).fetchone() == ("evidence_ready",)
                assert db.execute("SELECT review_state FROM upload_ledger").fetchone() == ("pending_review",)
            assert next(iter(app.state.evidence.values()))["state"] == "READY"
            svc.client.system = "RD"
            assert not svc.operation("tasks")["items"]
            with pytest.raises(NativePlatformError, match="factory_mfg_only|sn_domain_mismatch"):
                svc.operation("factory_submit", params)
            assert Path(params["path"]).is_file()
    finally:
        svc.close()
        store.close()
