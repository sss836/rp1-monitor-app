"""Per-archive evidence jobs survive restarts independently of the CSV receipt."""

import hashlib
import logging
from pathlib import Path
from uuid import UUID

from .chunked_upload import ChunkedUploader
from .factory_bridge import BridgeError
from .factory_evidence_bundle import build_bundle
from .logging_setup import new_incident
from .platform_settings import PlatformSettings
from .upload_ledger import private_db

LOG = logging.getLogger("rp1.platform")


def submit_evidence(service, store, ledger, task_key, *, resume=False):
    with private_db(ledger.path) as db:
        row = db.execute("SELECT * FROM upload_ledger WHERE task_key=?", (task_key,)).fetchone()
        version = db.execute("SELECT software_version FROM evidence_trace_versions WHERE task_key=?", (task_key,)).fetchone()
        session = service.session()
        if (not row or not row["archive_id"] or session.get("system") != "MFG" or row["system"] != "MFG"
                or row["platform_url"] != service.client.base_url or row["account_id"] != session["user"]["id"]
                or row["status"] == "superseded"):
            raise ValueError("证据任务与当前账号或归档不符")
        if not row["trace_sha256"]:
            return {"evidence_status": "none"}
        if resume and row["status"] not in {"pending_review", "approved", "rejected", "evidence_uploading", "evidence_ready"}:
            raise ValueError("须先完成结果与追溯清单提交")
        job = db.execute("""SELECT * FROM evidence_tasks WHERE task_key=? AND status IN ('uploading','ready')
                            ORDER BY id DESC LIMIT 1""", (task_key,)).fetchone()
    try:
        ledger.evidence_status(task_key, "evidence_uploading")
        if job is None:
            if row["selected_cases"]:
                raise ValueError("未找到已冻结的选传证据包，请核对本机提交记录")
            settings = PlatformSettings(service.state_dir)
            bundle = build_bundle(store, row["sn"], csv_sha256=row["csv_sha256"], trace_sha256=row["trace_sha256"],
                                  trace_version=version[0] if version else None,
                                  report_uploader=row["report_uploader"],
                                  include_segment_sqlite=settings.values.get("include_segment_sqlite") is True,
                                  out_dir=store.directory / "evidence-bundles")
            digest = bundle.bundle_sha256
            with private_db(ledger.path) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""UPDATE evidence_tasks SET status='superseded'
                              WHERE task_key=? AND bundle_sha256!=? AND status!='superseded'""", (task_key, digest))
                db.execute("""INSERT INTO evidence_tasks(task_key,bundle_sha256,bundle_bytes,manifest_sha256,path,status)
                              VALUES(?,?,?,?,?,'uploading') ON CONFLICT(task_key,bundle_sha256)
                              DO UPDATE SET status='uploading'""",
                           (task_key, digest, bundle.bundle_bytes, bundle.manifest_sha256, str(bundle.path)))
                job = db.execute("SELECT * FROM evidence_tasks WHERE task_key=? AND bundle_sha256=?", (task_key,digest)).fetchone()
        digest = job["bundle_sha256"]
        key = hashlib.sha256(f"{row['archive_id']}:{digest}".encode()).hexdigest()
        ledger.set_evidence(task_key, digest)
        body = {field: job[field] for field in ("bundle_sha256", "bundle_bytes", "manifest_sha256")}
        uploader = ChunkedUploader(service.client)
        uploader.upload(f"/api/v1/factory/robot-result-archives/{UUID(row['archive_id'])}/evidence", body,
                        "/api/v1/factory/evidence/{evidence_id}", Path(job["path"]), digest, key, cancel_event=service._event)
        with private_db(ledger.path) as db:
            db.execute("UPDATE evidence_tasks SET status='ready' WHERE id=?", (job["id"],))
        ledger.evidence_status(task_key, "evidence_ready")
        return {"evidence_status": "evidence_ready", "evidence_sha256": digest}
    except Exception as exc:
        incident = new_incident()
        code = exc.code if isinstance(exc, BridgeError) else "evidence_incomplete"
        if isinstance(exc, BridgeError) and exc.status == 426:
            service.upload_refused = True
        LOG.exception("factory.evidence_incomplete", extra={"code": code, "incident": incident})
        ledger.evidence_status(task_key, "evidence_uploading", error=code)
        return {"evidence_status": "evidence_uploading", "incident": incident,
                "message": f"证据未上传完成，可重试（诊断编号 {incident}）。"}
