from contextlib import closing
from unittest.mock import Mock

import pytest

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.sn_plan import verify_upload


def test_upload_checks_current_plan_without_requiring_a_work_order(tmp_path):
    client = Mock(base_url="https://fake.invalid")
    client.session.return_value = {"user": {"id": "fixture"}}
    with closing(FactoryStore(tmp_path / "factory")) as store:
        client.call.return_value = {"sn": "test", "in_plan": False}
        verify_upload(store, client, "test", "24轴")
        client.call.assert_called_once_with("GET", "/api/v1/factory/sn-plan?sn=test")
        assert store.db.execute("SELECT count(*) FROM sn_plan_snapshot").fetchone()[0] == 0

        client.call.return_value = {"sn": "test", "model": "28轴", "in_plan": True,
                                    "work_order": {"order_no": "W-1"}}
        with pytest.raises(NativePlatformError, match="sn_plan_model_mismatch"):
            verify_upload(store, client, "test", "24轴")
        verify_upload(store, client, "test", "28轴")
        assert store.db.execute("SELECT work_order_no FROM sn_plan_snapshot").fetchone()[0] == "W-1"
        for reply in ({}, {"sn": "other", "in_plan": False}, {"sn": "test", "in_plan": "false"}):
            client.call.return_value = reply
            with pytest.raises(NativePlatformError, match="sn_plan_invalid"):
                verify_upload(store, client, "test", "28轴")
        client.call.side_effect = NativePlatformError("network_error")
        with pytest.raises(NativePlatformError, match="network_error"):
            verify_upload(store, client, "test", "28轴")
