from contextlib import closing

from rp1_monitor.factory_store import FactoryStore


def test_all_evidence_and_audit_tables_have_dirty_triggers(tmp_path):
    with closing(FactoryStore(tmp_path)) as store:
        tables = {
            r[0]
            for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if "sn" in [c[1] for c in store.db.execute(f'PRAGMA table_info("{r[0]}")')]
        }
        triggers = {
            r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert all(
            f"dirty_{t}_{action}" in triggers
            for t in tables - {"record_dirty", "sn_domain"}
            for action in ("INSERT", "UPDATE")
        )
        store.set_model_dof("sn", 24)
        (before,) = store.db.execute("SELECT generation FROM record_dirty WHERE sn='sn'").fetchone()
        store.set_model_dof("sn", 28)
        (after,) = store.db.execute("SELECT generation FROM record_dirty WHERE sn='sn'").fetchone()
        assert after > before
