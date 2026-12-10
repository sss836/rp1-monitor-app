import hashlib
import json
import tarfile
from contextlib import closing
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pytest

from rp1_monitor.factory_evidence_bundle import build_bundle
from rp1_monitor.factory_store import FactoryStore


def exported(store, sn, dest):
    path = Path(store.export_result_summary(sn, dest))
    return dict(csv_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                trace_sha256=hashlib.sha256(Path(str(path) + ".trace.json").read_bytes()).hexdigest())


def test_reproducible_single_sample_and_hash_failures(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as store:
        sn, other = "SYN/first", "SYN/second"
        store.set_model_dof(sn, 24)
        store.set_model_dof(other, 24)
        ids = [str(uuid4()), str(uuid4())]
        for sample, uid in zip((sn, other), ids):
            store.save_board_snapshot(sample, "SYNTHETIC-ROBOT", "simulated", {"RP002": {
                "id": "RP002", "report_id": uid, "source_kind": "simulated", "robot_id": "SYNTHETIC-ROBOT",
                "result": "skip", "created_at": "2026-11-30T00:00:00+00:00", "tui_version": "fixture",
                "message": "合成来源", "details": {}}})
        kwargs = exported(store, sn, tmp_path / "exports")
        bundle = build_bundle(store, sn, **kwargs, out_dir=tmp_path / "first")
        again = build_bundle(store, sn, **kwargs, out_dir=tmp_path / "second")
        assert bundle.path.read_bytes() == again.path.read_bytes()
        assert bundle.path.stat().st_size == bundle.bundle_bytes
        assert bundle.path.stat().st_mode & 0o777 == 0o600
        with tarfile.open(bundle.path, mode="r:") as tar:
            names = tar.getnames()
            assert names[0] == "manifest.json" and names[1:] == sorted(names[1:])
            assert f"board/{ids[0]}.json" in names and f"board/{ids[1]}.json" not in names
            assert all(not PurePosixPath(n).is_absolute() and ".." not in PurePosixPath(n).parts for n in names)
            manifest = json.loads(tar.extractfile(tar.getmember("manifest.json")).read())
            assert all(f["source_kind"] == "simulated" for f in manifest["files"])
        with pytest.raises(ValueError):
            build_bundle(store, sn, **kwargs, max_bytes=1, out_dir=tmp_path / "first")
        with store.db:
            store.db.execute("UPDATE board_evidence SET sha256=? WHERE sn=?", ("0" * 64, sn))
        with pytest.raises(ValueError):
            build_bundle(store, sn, **kwargs, out_dir=tmp_path / "first")


def test_shared_board_run_keeps_each_original_check(tmp_path):
    shared = str(uuid4())
    with closing(FactoryStore(tmp_path / "factory")) as store:
        checks = {plugin: {"report_id": shared, "source_kind": "simulated", "robot_id": "SYN",
                           "result": "skip", "created_at": "2026-11-30T00:00:00+00:00",
                           "tui_version": "fixture", "message": plugin, "details": {}}
                  for plugin in ("RP020", "RP021", "RP022")}
        store.save_board_snapshot("SYN", "SYN", "simulated", checks)
        bundle = build_bundle(store, "SYN", **exported(store, "SYN", tmp_path / "exports"),
                              out_dir=tmp_path / "bundles")
        with tarfile.open(bundle.path) as archive:
            files = json.load(archive.extractfile("manifest.json"))["files"]
            board = {f["path"]: f["sha256"] for f in files if f["kind"] == "board_report"}
            assert len(board) == len(checks)
            for plugin, payload, sha in store.db.execute("SELECT plugin_id,payload,sha256 FROM board_evidence"):
                name = f"board/{plugin}/{shared}.json"
                assert archive.extractfile(name).read() == payload.encode()
                assert board[name] == sha


def test_symlinked_motor_receipt_rejected(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as store:
        src = tmp_path / f"motor-firmware-{uuid4()}.json"
        src.write_text('{"sn":"TEST","request":{"operation":"check"},"result":{}}')
        store.set_model_dof("TEST", 24)
        att = store.add_attachment("TEST", 1, src)
        kwargs = exported(store, "TEST", tmp_path / "exports")
        destination = store.attachments / att["attachment_id"]
        destination.unlink()
        destination.symlink_to(src)
        with pytest.raises((OSError, ValueError)):
            build_bundle(store, "TEST", **kwargs, out_dir=tmp_path / "bundles")


def test_capture_digest_is_checked_before_packaging(tmp_path):
    from test_dexhand import replay

    with closing(FactoryStore(tmp_path / "factory")) as store:
        store.set_model_dof("SYN", 28)
        saved = store.save_dexhand("SYN", "fixture", "simulated", replay())
        kwargs = exported(store, "SYN", tmp_path / "exports")
        with store.db:
            row = store.db.execute("SELECT * FROM dexhand_capture_hashes WHERE capture_id=?", (saved["id"],)).fetchone()
            assert row["origin"] == "recorded"
            store.db.execute("UPDATE dexhand_capture_hashes SET sha256=? WHERE capture_id=?", ("f"*64,saved["id"]))
        with pytest.raises(ValueError, match="SHA256"):
            build_bundle(store, "SYN", **kwargs, out_dir=tmp_path / "bundles")
