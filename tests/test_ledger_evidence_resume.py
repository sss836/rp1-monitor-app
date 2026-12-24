"""Use private temporary stores and an in-memory platform. No real robot or reports."""

import base64
from contextlib import closing

import pytest
from fakes.fake_ledger import LedgerPlatform

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync
from rp1_monitor.factory_store import FactoryStore


def test_older_backup_cannot_replace_newer_pairing_or_manual_result(tmp_path):
    sn = "SYNTHETIC-RESTORE"
    with closing(FactoryStore(tmp_path / "old")) as old, closing(FactoryStore(tmp_path / "new")) as current:
        old.save_estop_pairing(sn, "fail")
        backup = evidence.items(old, sn)
        current.save_estop_pairing(sn, "pass")
        first = next(r for r in current.report_rows(sn) if r["row_key"] == "SYS-012")
        current.save_report_edits(sn, [dict(row_key="SYS-012", source_token=first["source_token"],
                                             edit_token=first["edit_token"], fields={"notes": "本机复核"})])
        evidence.merge(current, sn, [backup], {})
        evidence.merge(current, sn, [backup], {})
        after = next(r for r in current.report_rows(sn) if r["row_key"] == "SYS-012")
        assert after["verdict"] == "通过" and after["notes"] == "本机复核"
        assert [r["status"] for r in current.estop_pairing(sn)["history"]] == ["fail", "pass"]


def test_newer_failed_backup_wins_and_an_older_replay_remains_history(tmp_path):
    sn = "SYNTHETIC-RESTORE"
    with closing(FactoryStore(tmp_path / "old")) as old, closing(FactoryStore(tmp_path / "new")) as newer:
        old.save_estop_pairing(sn, "pass")
        backup = evidence.items(old, sn)
        newer.save_estop_pairing(sn, "fail")
        evidence.merge(old, sn, [evidence.items(newer, sn)], {})
        evidence.merge(old, sn, [backup], {})
        assert old.estop_pairing(sn)["status"] == "fail"
        assert next(r["verdict"] for r in old.report_rows(sn) if r["row_key"] == "SYS-012") == "不通过"
        assert len(old.estop_pairing(sn)["history"]) == 2


@pytest.mark.parametrize("corrupt", [False, True])
def test_resume_rechecks_saved_blocks_and_publishes_only_complete_files(tmp_path, monkeypatch, corrupt):
    monkeypatch.setattr(evidence, "BLOCK", 4)
    chunks = [b"1234", b"5678", b"9"]
    sha = evidence.digest(b"".join(chunks))
    manifest = dict(sha256=sha, size=9, parts=[evidence.digest(b) for b in chunks])
    calls = []

    class Download:
        def call(self, method, path):
            assert method == "GET"
            i = int(path.split("/")[-1])
            calls.append(i)
            if calls == [0, 1]:
                raise TimeoutError
            return {"data": base64.b64encode(chunks[i])}

    with pytest.raises(TimeoutError):
        evidence.fetch(Download(), "/backup", manifest, tmp_path)
    assert not (tmp_path / sha).exists()
    partial = tmp_path / (sha + ".partial")
    assert partial.read_bytes() == chunks[0]
    if corrupt:
        partial.write_bytes(b"oops")
    target = evidence.fetch(Download(), "/backup", manifest, tmp_path)
    assert target.read_bytes() == b"".join(chunks)
    assert target.stat().st_mode & 0o777 == 0o400 and not partial.exists()
    assert evidence.fetch(Download(), "/backup", manifest, tmp_path) == target
    assert calls == ([0, 1, 0, 1, 2] if corrupt else [0, 1, 1, 2])


def test_bad_download_never_replaces_an_original(tmp_path):
    sha = evidence.digest(b"ok")
    manifest = dict(sha256=sha, size=2, parts=[sha])

    class Download:
        def call(self, method, path):
            return {"data": base64.b64encode(b"no")}

    with pytest.raises(ValueError, match="分块校验失败"):
        evidence.fetch(Download(), "/backup", manifest, tmp_path)
    assert not (tmp_path / sha).exists()
    (tmp_path / sha).write_bytes(b"original")
    with pytest.raises(ValueError, match="未覆盖"):
        evidence.fetch(Download(), "/backup", manifest, tmp_path)
    assert (tmp_path / sha).read_bytes() == b"original"


@pytest.mark.parametrize("closed", [False, True])
def test_interrupted_restore_keeps_inventory_and_rechecks_cycle_before_merge(tmp_path, monkeypatch, closed):
    sn, cid = "RP1-0001", "RP1-0001#1"
    platform = LedgerPlatform()
    with closing(FactoryStore(tmp_path / "source")) as source:
        source.set_model_dof(sn, 28)
        ledger_sync.ensure(source)
        entry = {"row_key": "SYS-002", "record_id": "test-1", "observed_at": "2026-01-01T00:00:00Z",
                 "row": {"sample_id": sn, "robot_id": "RP-1", "source_kind": "human", "verdict": "通过"}}
        ledger_sync.record_entries(source, sn, [entry], origin="A", operator="A")
        ledger_sync.sync_backend(source, platform, sn)
        manifest, blocks = evidence.prepare(source, sn, cid, tmp_path)
    snapshot = {"manifest": manifest, "fingerprint": evidence.digest(evidence.encode(manifest))}
    original = platform.call
    attempts = []

    def download(method, path, **kwargs):
        assert method == "GET"
        if path.endswith("/backup"):
            return {"items": [snapshot]}
        if "/files/" in path:
            attempts.append(path)
            if len(attempts) == 1:
                raise TimeoutError
            if closed:
                platform.cycle["state"] = "CLOSED"
            path, _ = blocks[manifest["files"][0]["parts"][0]]
            return {"data": base64.b64encode(path.read_bytes())}
        return original(method, path, **kwargs)

    monkeypatch.setattr(platform, "call", download)
    with closing(FactoryStore(tmp_path / "new")) as dest:
        with pytest.raises(TimeoutError):
            evidence.restore(dest, platform, sn, 1, "B")
        state = ledger_sync.status(dest, sn)
        assert state["event_count"] == 1 and state["unsent"] == 0
        assert next(r for r in state["rows"] if r["row_key"] == "SYS-002")["original"] == "通过"
        if closed:
            with pytest.raises(ValueError, match="轮次已变化"):
                evidence.restore(dest, platform, sn, 1, "B")
            assert dest.db.execute("SELECT dof FROM sn_models WHERE sn=?", (sn,)).fetchone() is None
        else:
            restored = evidence.restore(dest, platform, sn, 1, "B")
            assert restored["recovered"] == 1 and restored["missing_summaries"] == 0
            assert dest.model_dof(sn) == 28
            assert state["basis_digest"] == restored["basis_digest"]
        assert not platform.submissions
