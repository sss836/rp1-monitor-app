import hashlib
import stat
from contextlib import closing
from unittest.mock import Mock

import pytest
from test_factory_bridge import archive_receipt, csv_file
from test_platform_native import FakePlatform

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService
from rp1_monitor.upload_ledger import UploadLedger, private_db


def test_fake_submit_receipt_lock_review_supersede_and_destination(tmp_path):
    state, factory = tmp_path / "platform", tmp_path / "data"
    service = NativePlatformService(state, factory_directory=factory)
    client = FakePlatform()
    client.user = client.session()["user"]
    service.client = client
    csv = csv_file(tmp_path)
    p = dict(
        path=str(csv),
        source_id="PC-01",
        robot_id="test",
        source_kind="real",
        verified=True,
        completed=True,
        reason="逐项核实",
        report_uploader="李明",
        expected_sha256=hashlib.sha256(csv.read_bytes()).hexdigest(),
    )
    client.upload_result = Mock(side_effect=lambda meta, *args: archive_receipt(meta))
    with closing(FactoryStore(factory)) as store:
        with pytest.raises(NativePlatformError, match="factory_mfg_only"):
            service.operation("factory_submit", p)
        client.upload_result.assert_not_called()
        original_session = client.session()
        client.session = lambda: {**original_session, "system": "MFG", "user": {**original_session["user"], "system": "MFG"}}
        plan = {"sn": "SN-01", "in_plan": True, "model": "24轴", "work_order": {"order_no": "test"}}
        client.call = Mock(return_value=plan)
        first = service.operation("factory_submit", p)["receipt"]
        assert store.sn_domain("SN-01")["locked"]
    ledger = UploadLedger(factory)
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    pending, _ = ledger.latest()
    csv_id = pending["SN-01"]["archive_id"]
    assert csv_id == first["id"]
    assert pending["SN-01"]["status"] == "pending_review"
    assert pending["SN-01"]["report_uploader"] == "李明"
    client.call = Mock(
        return_value=dict(
            first, status="APPROVED", revision=2, review={"approvers": ["qa", "qa2"], "comments": ["已核对", "同意"]}
        )
    )
    url = client.base_url
    client.base_url += "/other"
    assert ledger.refresh_reviews(client) == ledger.refresh_reviews(None) == 0
    client.call.assert_not_called()
    client.base_url = url
    assert service.operation("local_reviews")["refreshed"] == 1
    assert ledger.latest()[0]["SN-01"]["reviewer"] == "qa、qa2"
    assert ledger.latest()[0]["SN-01"]["review_comment"] == "已核对；同意"
    with private_db(ledger.path) as db:
        db.execute("UPDATE upload_ledger SET reviewer=NULL,review_comment=NULL")
    assert ledger.refresh_reviews(client) == 0
    assert ledger.refresh_reviews(client, backfill=True) == 1
    assert ledger.latest()[0]["SN-01"]["reviewer"] == "qa、qa2"
    client.call = Mock(return_value=plan)
    service.operation("factory_submit", dict(p, reason="复核后重提"))
    with private_db(ledger.path) as db:
        assert [r[0] for r in db.execute("SELECT status FROM upload_ledger ORDER BY id")] == [
            "superseded",
            "pending_review",
        ]
        assert [
            r[0]
            for r in db.execute(
                "SELECT to_status FROM upload_ledger_events WHERE ledger_id=1 ORDER BY id"
            )
        ] == ["queued", "uploading", "pending_review", "approved", "approved", "superseded"]
    latest, _ = ledger.latest()
    new = latest["SN-01"]
    client.call = Mock(return_value={"id": new["archive_id"], "sha256": new["csv_sha256"], "revision": 3, "status": "SUPERSEDED"})
    assert ledger.refresh_reviews(client) == 1
    assert ledger.latest()[0]["SN-01"]["status"] == "superseded"
    service.close()


def test_simulated_marker_is_refused_even_if_label_changed(tmp_path):
    service = NativePlatformService(tmp_path / "platform")
    client = FakePlatform()
    session = client.session()
    session["system"] = session["user"]["system"] = "MFG"
    client.session = lambda: session
    client.upload_result = Mock()
    service.client = client
    csv = csv_file(tmp_path, note="simulated")
    with pytest.raises(NativePlatformError, match="simulated_not_accepted"):
        service.operation(
            "factory_submit",
            dict(
                path=str(csv),
                source_id="PC-01",
                robot_id="test",
                source_kind="real",
                verified=True,
                completed=True,
                reason="核实",
                report_uploader="陈芳",
            ),
        )
    client.upload_result.assert_not_called()


def test_historical_ledger_migration_and_superseded_evidence(tmp_path):
    import sqlite3

    path = tmp_path / "upload-ledger.sqlite"
    with private_db(path) as db:
        db.executescript("""
            CREATE TABLE upload_ledger(id INTEGER PRIMARY KEY,sn TEXT,system TEXT,platform_url TEXT,account_id TEXT,
                account_name TEXT,source_id TEXT,csv_sha256 TEXT,trace_sha256 TEXT,evidence_sha256 TEXT,task_key TEXT,
                archive_id TEXT,status TEXT CHECK(status IN ('queued','pending_review','superseded')),
                review_revision INTEGER,reviewer TEXT,review_comment TEXT,submitted_at TEXT,updated_at TEXT,last_error TEXT);
            CREATE TRIGGER ledger_no_delete BEFORE DELETE ON upload_ledger
                BEGIN SELECT RAISE(ABORT,'retain submission history'); END;
            INSERT INTO upload_ledger(id,sn,system,platform_url,account_id,account_name,source_id,csv_sha256,
                task_key,status,submitted_at,updated_at)
                VALUES(7,'fixture','MFG','url','user','name','pc','sha','old-key','pending_review','one','two');
        """)
    ledger = UploadLedger(tmp_path)
    assert ledger.latest()[0]["fixture"]["review_state"] == "pending_review"
    with private_db(path) as db:
        db.execute("""INSERT INTO evidence_tasks(task_key,bundle_sha256,bundle_bytes,manifest_sha256,path,status)
                      VALUES('old-key','digest',8,'manifest','/fixture','uploading')""")
    ledger.enqueue("fixture", "MFG", "url", {"id": "user"}, {"source_id": "pc", "sha256": "next"}, "new-key")
    with private_db(path) as db:
        assert db.execute("SELECT status FROM evidence_tasks WHERE task_key='old-key'").fetchone()[0] == "superseded"
        assert db.execute("SELECT status FROM upload_ledger_u2 WHERE id=7").fetchone()[0] == "pending_review"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM upload_ledger WHERE id=7")
