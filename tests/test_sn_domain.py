import sqlite3
from contextlib import closing

import pytest

from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.local_records import domain_guard, workstation_type


def test_station_default_immutable_history_and_receipt_lock(tmp_path):
    assert workstation_type(tmp_path) == "MFG"
    (tmp_path / "settings.json").write_text('{"workstation_type":"RD"}')
    with closing(
        FactoryStore(tmp_path / "factory", workstation_type=workstation_type(tmp_path))
    ) as store:
        assert store.sn_domain("sample")["system"] == "RD"
        with domain_guard(store, "sample"), pytest.raises(ValueError, match="正在进行"):
            store.set_sn_domain("sample", "MFG", "op")
        store.set_sn_domain("sample", "MFG", "op")
        store.lock_sn_domain("sample", "MFG", "op")
        with pytest.raises(ValueError, match="锁定"):
            store.set_sn_domain("sample", "RD", "op")
        assert store.sn_domain("sample")["locked"]
        assert [
            tuple(r)
            for r in store.db.execute(
                "SELECT previous,system,locked FROM sn_domain_history ORDER BY id"
            )
        ] == [(None, "RD", 0), ("RD", "MFG", 0), ("MFG", "MFG", 1)]
        with pytest.raises(sqlite3.IntegrityError):
            store.db.execute("DELETE FROM sn_domain_history")


@pytest.mark.parametrize("system", ["MFG", "RD"])
def test_service_store_uses_configured_station_type_not_user_settings(tmp_path, system):
    from rp1_monitor.platform_workspace import NativePlatformService

    state = tmp_path / "platform"
    state.mkdir(mode=0o700)
    other = "RD" if system == "MFG" else "MFG"
    (state / "settings.json").write_text('{"workstation_type":"%s"}' % other)
    service = NativePlatformService(state, factory_directory=tmp_path / "factory")
    try:
        service.operation("configure", {"url": "https://platform.invalid", "system": system, "workstation_type": system})
        with closing(service._records_store()) as store:
            assert store.workstation_type == system
            assert store.sn_domain("sample")["system"] == system
    finally:
        service.close()
