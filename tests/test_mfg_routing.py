import hashlib
from pathlib import Path

import pytest
from fakes.fake_mfg_backend import ARCHIVES, add_evidence_routes, fake_mfg_backend, run_fake

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService


def finalize_fixture_results(store, sn, final_cases=None):
    rows = store.report_rows(sn)
    edits = [dict(row_key=r["row_key"], source_token=r["source_token"],
                  fields={"verdict": "不通过"}, reason="合成测试用例的失败结论")
             for r in rows
             if (final_cases is None or r["case_code"] in final_cases)
             and r["verdict"] in {"未测试", "待复核", "中断"}]
    store.save_report_edits(sn, edits, station_id=rows[0]["station_id"])


def submit_input(store, tmp_path, final_cases=None):
    store.save_report_edits("", [], "SYNTHETIC-PC")
    store.set_model_dof("SYNTHETIC-SN", 24)
    finalize_fixture_results(store, "SYNTHETIC-SN", final_cases)
    path = store.export_result_summary("SYNTHETIC-SN", tmp_path / "exports")
    return {"path": str(path), "robot_id": "SYNTHETIC", "source_id": "SYNTHETIC-PC", "source_kind": "real",
            "verified": True, "completed": True, "reason": "合成契约输入，仅测试回执", "report_uploader": "李明"}


@pytest.mark.parametrize("drop_evidence_reply", [False, True])
def test_freeze_retry_version_and_route(tmp_path, monkeypatch, drop_evidence_reply):
    app = fake_mfg_backend()
    add_evidence_routes(app)
    app.state.drop_evidence_reply = drop_evidence_reply

    @app.get("/api/v1/hmi/updates/latest")
    def latest():
        return {"data": {"release": None, "available": False, "upload_allowed": True, "min_supported_version": None}}

    store = FactoryStore(tmp_path / "factory")
    svc = NativePlatformService(tmp_path / "station-platform", factory_directory=store.directory)
    try:
        with run_fake(app) as url:
            svc.operation("configure", {"url": url, "allow_http": True, "system": "MFG"})
            svc.operation("login", {**app.state.account, "workstation": "SYNTHETIC-PC"})
            sample = "SYNTHETIC-SN"
            assert not app.state.plans
            params = submit_input(store, tmp_path)
            params.update(freeze_local_evidence=True, expected_sha256=hashlib.sha256(Path(params["path"]).read_bytes()).hexdigest())
            store.set_sn_domain(sample, "RD", "fixture")
            with pytest.raises(NativePlatformError, match="sn_domain_mismatch"):
                svc.operation("factory_submit", params)
            store.set_sn_domain(sample, "MFG", "fixture")
            for invalid in ("", "sxy", "站点系统管理员"):
                with pytest.raises(NativePlatformError, match="report_uploader_name_required"):
                    svc.operation("factory_submit", {**params, "report_uploader": invalid})
            assert not app.state.archives and not svc.operation("tasks")["items"]
            with pytest.raises(NativePlatformError, match="simulated_not_accepted"):
                svc.operation("factory_submit", {**params, "source_kind": "simulated"})
            app.state.failures[ARCHIVES] = (426, "upload_version_too_old")
            with pytest.raises(NativePlatformError, match="upload_version_too_old"):
                svc.operation("factory_submit", params)
            task = svc.operation("tasks")["items"][0]
            assert task["status"] == "upgrade_required"
            from rp1_monitor.upload_ledger import UploadLedger, private_db

            with private_db(UploadLedger(store.directory).path) as db:
                frozen = db.execute("SELECT path FROM evidence_tasks WHERE task_key=?", (task["task_id"],)).fetchone()
                assert frozen and Path(frozen[0]).is_file()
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
