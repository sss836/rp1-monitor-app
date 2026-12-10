"""Project-scoped uploads through the production service to a loopback test receiver."""

import csv
import hashlib
import io
import json
import subprocess
import tarfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from fakes.fake_mfg_backend import ARCHIVES, add_evidence_routes, fake_mfg_backend, run_fake
from test_mfg_routing import submit_input

from rp1_monitor.factory_bridge import BridgeError
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.factory_trace_upload import select_project_rows, validate_trace
from rp1_monitor.platform_workspace import NativePlatformService
from rp1_monitor.upload_ledger import UploadLedger, private_db

SN = "SYNTHETIC-SN"


def test_partial_csv_trace_evidence_retry_after_retest(tmp_path):
    app = fake_mfg_backend()
    app.state.accept_simulated = True
    app.state.plans[SN] = {"sn": SN, "in_plan": True, "model": "24轴", "work_order": {"order_no": "TEST"}}
    add_evidence_routes(app)

    with closing(FactoryStore(tmp_path / "factory")) as store, run_fake(app) as url:
        svc = NativePlatformService(tmp_path / "pc", factory_directory=store.directory, accept_simulated_for_testing=True)
        try:
            svc.operation("configure", {"url": url, "system": "MFG", "allow_http": True})
            svc.operation("login", {**app.state.account, "workstation": "SYNTHETIC-PC"})
            plan = svc.operation("sn_plan", {"sn": SN, "model": "24轴"})["plan"]
            svc.operation("sn_plan_confirm", {"sn": SN, "model": "24轴", "plan": plan})
            store.set_sn_domain(SN, "MFG", "fixture")
            report_id = str(uuid4())
            store.save_board_snapshot(SN, "SYNTHETIC", "simulated", {"RP002": {
                "id": "RP002", "report_id": report_id, "source_kind": "simulated", "robot_id": "SYNTHETIC",
                "result": "skip", "created_at": "2026-11-30T00:00:00+00:00", "tui_version": "fixture",
                "message": "synthetic board evidence", "details": {}}})
            store.save_light_observation(SN, True)
            motor = tmp_path / f"motor-firmware-{uuid4()}.json"
            motor.write_text(json.dumps({"sn": SN, "request": {"operation": "check"}, "result": {}}))
            store.add_attachment(SN, 1, motor)
            params = submit_input(store, tmp_path, final_cases={"SYS-001", "SYS-010"})
            path = Path(params["path"])
            original = path.read_bytes()
            original_sha = hashlib.sha256(original).hexdigest()
            params.update(source_kind="simulated", selected_cases=["SYS-001", "SYS-010"], expected_sha256=original_sha)
            for scope in ({}, {"selected_cases": params["selected_cases"]}):
                wrong_robot = {k: v for k, v in params.items() if k != "selected_cases"}
                with pytest.raises(BridgeError, match="factory_robot_identity_mismatch"):
                    svc.operation("factory_submit", {**wrong_robot, **scope, "robot_id": "OTHER"})
            with pytest.raises(BridgeError, match="changed_since_preview"):
                svc.operation("factory_submit", {**params, "expected_sha256": "stale"})
            for invalid in ([], ["SYS-001", "SYS-001"], ["SYS-900"], ["SYS-010/walking"]):
                with pytest.raises(BridgeError, match="invalid_selected_cases"):
                    svc.operation("factory_submit", {**params, "selected_cases": invalid})
            for scope in ({}, {"selected_cases": ["SYS-009"]}):
                with pytest.raises(BridgeError, match="factory_final_verdict_required"):
                    svc.operation("factory_submit", {**{k: v for k, v in params.items() if k != "selected_cases"}, **scope})
            assert not app.state.archives and not svc.operation("tasks")["items"]
            assert not app.state.archives
            app.state.failures[ARCHIVES + "/partial"] = (503, "network_error")
            with pytest.raises(BridgeError, match="network_error"):
                svc.operation("factory_submit", params)
            task = svc.operation("tasks")["items"][0]
            assert task["original_csv_sha256"] == original_sha
            assert task["selected_cases"] == params["selected_cases"]
            with private_db(UploadLedger(store.directory).path) as db:
                bundle_path = Path(db.execute("SELECT path FROM evidence_tasks WHERE task_key=?", (task["task_id"],)).fetchone()[0])
                assert bundle_path.is_file()
            # Simulate a retest and a PC restart after the freeze, before the CSV was acknowledged.
            store.save_board_snapshot(SN, "SYNTHETIC", "simulated", {"RP002": {
                "id": "RP002", "report_id": str(uuid4()), "source_kind": "simulated", "robot_id": "SYNTHETIC",
                "result": "skip", "created_at": "2026-12-01T00:00:00+00:00", "tui_version": "fixture",
                "message": "later board evidence", "details": {}}})
            del app.state.failures[ARCHIVES + "/partial"]
            app.state.drop_evidence_reply = True
            old_client = svc.client
            svc.client = None
            svc.close()
            svc = NativePlatformService(tmp_path / "pc", factory_directory=store.directory, accept_simulated_for_testing=True)
            svc.client = old_client
            result = svc.operation("retry", {"task_id": task["task_id"]})
            assert result["items"][0]["status"] == "evidence_uploading"
            svc.operation("retry", {"task_id": task["task_id"]})
            assert svc.operation("tasks")["items"][0]["status"] == "sent"
            assert path.read_bytes() == original and (ARCHIVES not in [call[1] for call in app.state.calls])
            aid, archive = next(iter(app.state.archives.items()))
            assert len(app.state.archives) == 1 and archive["sha256"] == task["sha256"]
            raw = app.state.csv_bytes[aid]
            assert raw == select_project_rows(original, params["selected_cases"])
            values = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))[1:]
            assert len(values) == 21 and {r[7] for r in values} == set(params["selected_cases"])
            trace = json.loads(app.state.trace_bytes[aid])
            keys = {r["row_key"] for r in trace["rows"]}
            assert all(r["row_key"] in keys for r in trace["source_history"] + trace["edit_history"])
            assert validate_trace(app.state.trace_bytes[aid], raw) == task["trace_sha256"]
            bundle = next(iter(app.state.evidence.values()))
            assert bundle["state"] == "READY" and bundle["bytes"] == bundle_path.read_bytes()
            with tarfile.open(fileobj=io.BytesIO(bundle["bytes"])) as tar:
                assert tar.extractfile("trace.json").read() == app.state.trace_bytes[aid]
                assert [p for p in tar.getnames() if p.startswith("board/")] == [f"board/{report_id}.json"]
                assert not any(name.startswith("motor/") for name in tar.getnames())
                pdf = tar.extractfile("report.pdf").read()
            from shutil import which

            if which("pdftotext"):
                report = subprocess.run(["pdftotext", "-", "-"], input=pdf, capture_output=True, check=True).stdout
                assert b"SYS-001" in report and b"SYS-008" not in report and b"SYS-002" not in report
                assert "李明" in report.decode()
        finally:
            svc.close()


def test_disjoint_partial_jobs_remain_distinct(tmp_path):
    ledger = UploadLedger(tmp_path)
    user = {"id": str(uuid4())}
    def enqueue(task, codes):
        ledger.enqueue("SYN", "MFG", "synthetic", user,
                       {"source_id": "PC", "sha256": "a" * 64, "selected_cases": codes,
                        "original_csv_sha256": "b" * 64}, task)
    enqueue("A", ["SYS-001"])
    enqueue("B", ["SYS-002"])
    enqueue("C", ["SYS-001"])
    with private_db(ledger.path) as db:
        assert dict(db.execute("SELECT task_key,status FROM upload_ledger")) == {"A": "superseded", "B": "queued", "C": "queued"}


def test_explicit_resubmission_of_a_superseded_pending_envelope(tmp_path):
    from test_factory_bridge import csv_file

    from rp1_monitor.factory_bridge import Outbox, result_upload

    meta, raw = result_upload(csv_file(tmp_path), source="PC-01", kind="real", robot_id="test",
                              verified=True, completed=True, submit=True, reason="fixture", report_uploader="李明")
    site = "http://127.0.0.1:19999"
    user = {"id": str(uuid4())}
    ledger = UploadLedger(tmp_path)
    with closing(Outbox(tmp_path / "private/outbox.sqlite")) as box:
        original = box.enqueue(site, user["id"], meta, raw)
        ledger.enqueue(SN, "MFG", site, user, meta, original)
        newer = {**meta, "reason": meta["reason"] + "newer"}
        other = box.enqueue(site, user["id"], newer, raw)
        ledger.enqueue(SN, "MFG", site, user, newer, other)
        ledger.mark_superseded_outbox(box, SN)
        assert box.db.execute("SELECT status,payload FROM tasks WHERE task_key=?", (original,)).fetchone() == ("superseded", raw)
        repeated = box.enqueue(site, user["id"], meta, raw)
        assert repeated not in {original, other}
