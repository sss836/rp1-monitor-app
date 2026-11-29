from contextlib import closing
from pathlib import Path

from rp1_monitor.factory_result_summary import build_result_csv
from rp1_monitor.factory_store import FactoryStore


def test_bytes_match_export_and_repeat(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as store:
        store.set_model_dof("sn", 28)
        raw = build_result_csv(store, "sn")
        assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
        assert (
            raw
            == build_result_csv(store, "sn")
            == Path(store.export_result_summary("sn", tmp_path / "export")).read_bytes()
        )
