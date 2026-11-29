from unittest.mock import Mock

import pytest

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService
from rp1_monitor.sn_plan import verify_upload


def test_exception_and_model_confirmation(tmp_path):
    service = NativePlatformService(tmp_path / "site", factory_directory=tmp_path / "factory")
    store = FactoryStore(tmp_path / "factory")
    client = Mock()
    client.base_url = "https://fake.invalid"
    client.session.return_value = {"system": "MFG", "user": {"id": "fixture"}, "authenticated": True, "generation": 1}
    service.client = client
    params = {"sn": "test", "model": "24轴"}
    client.call.return_value = {"sn": "test", "model": "28轴", "in_plan": True, "work_order": {"order_no": "test"}}
    try:
        with pytest.raises(NativePlatformError, match="sn_plan_model_mismatch"):
            service.operation("sn_plan", params)
        client.call.return_value = {"sn": "test", "in_plan": False}
        plan = service.operation("sn_plan", params)["plan"]
        with pytest.raises(NativePlatformError, match="sn_plan_exception_required"):
            verify_upload(store, client, "test", "24轴")
        with pytest.raises(NativePlatformError, match="sn_plan_exception_required"):
            service.operation("sn_plan_confirm", {**params, "plan": plan, "reason": "限定原因"})
        service.operation("sn_plan_confirm", {**params, "plan": plan, "reason": "限定原因", "approved_by_name": "测试班组长"})
        verify_upload(store, client, "test", "24轴")
        client.base_url = "https://other.invalid"
        with pytest.raises(NativePlatformError, match="sn_plan_exception_required"):
            verify_upload(store, client, "test", "24轴")
        client.call.side_effect = NativePlatformError("network_error")
        with pytest.raises(NativePlatformError, match="network_error"):
            verify_upload(store, client, "test", "24轴")
    finally:
        service.close()
        store.close()
