from contextlib import closing
from unittest.mock import patch

from rp1_monitor import local_records
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.upload_ledger import UploadLedger


def test_projection_incremental_dirty_and_resubmit(tmp_path):
    with closing(FactoryStore(tmp_path)) as store:
        for sn in ("A", "B"):
            store.set_model_dof(sn, 24)
        ledger = UploadLedger(tmp_path)
        index = local_records.LocalRecordIndex(store, ledger)
        index.refresh()
        (result,) = index.list({"sn": "a", "model": "24轴", "system": "MFG"})
        assert sum(result.counts.values()) == len(
            [r for r in store.report_rows("A") if r["level"] == "项目"]
        )
        assert result.counts["不适用"] and not result.edited
        ledger.enqueue(
            "A",
            "MFG",
            "https://fake.example",
            {"id": "op", "name": "人"},
            {"source_id": "pc", "sha256": result.current_csv_sha256},
            "old",
        )
        with patch.object(local_records, "_csv_rows", wraps=local_records._csv_rows) as calculate:
            index.refresh()
            calculate.assert_not_called()
            store.set_model_dof("A", 28)
            index.refresh()
            assert [call.args[1] for call in calculate.call_args_list] == ["A"]
        (updated,) = index.list({"model": "28轴", "upload_state": "changed"})
        assert updated.sn == "A" and updated.account == "人" and updated.upload_system == "MFG"
        assert len(index.list({"attention": True})) == 2
