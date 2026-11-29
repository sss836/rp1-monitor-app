from unittest.mock import Mock

import pytest

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService
from rp1_monitor.software_update import UpdateCheck


def test_minimum_blocks_new_and_pending_uploads_only(tmp_path):
    service = NativePlatformService(tmp_path / "platform")
    service.client = Mock()
    service.client.session.return_value = {"authenticated": True, "generation": 1, "user": {"id": "fixture"}}
    service.update_check = UpdateCheck(False, None, "2.0", False)
    for action in ("factory_submit", "research_submit", "retry"):
        with pytest.raises(NativePlatformError, match="upload_version_too_old") as exc:
            service.operation(action)
        assert "2.0" in exc.value.message
    store = FactoryStore(tmp_path / "factory")
    try:
        store.set_model_dof("TEST", 24)
        assert store.export_result_summary("TEST", tmp_path / "export")
    finally:
        store.close()
