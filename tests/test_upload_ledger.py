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
    client.call = Mock(
        return_value=dict(
            first, status="APPROVED", revision=2, review={"reviewer": "qa", "comment": "已核对"}
        )
    )
    url = client.base_url
    client.base_url += "/other"
    assert ledger.refresh_reviews(client) == ledger.refresh_reviews(None) == 0
    client.call.assert_not_called()
    client.base_url = url
    assert service.operation("local_reviews")["refreshed"] == 1
    assert ledger.latest()[0]["SN-01"]["reviewer"] == "qa"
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
        ] == ["queued", "uploading", "pending_review", "approved", "superseded"]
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
            ),
        )
    client.upload_result.assert_not_called()
