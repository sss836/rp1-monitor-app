"""One-click recovery against an isolated station and the real SQLite store."""

import base64
from contextlib import closing

import pytest
from fakes.fake_ledger import LedgerPlatform

from rp1_monitor import ledger_evidence, ledger_sync, reimage
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_workspace import NativePlatformService

SN = "RP1-RESTORE"
CID = SN + "#1"


def test_probe_and_single_click_restore(tmp_path, monkeypatch):
    platform = LedgerPlatform(unified=True)
    platform.base_url = "https://factory.invalid"
    with closing(FactoryStore(tmp_path / "old")) as source:
        source.set_model_dof(SN, 28)
        source.manual_preview = (SN, "RP-1", "ros2")
        source.save_light_observation(SN, True)
        ledger_sync.ensure(source)
        ledger_sync.record_local(source, SN)
        state = ledger_sync.sync_backend(source, platform, SN)
        manifest, blocks = ledger_evidence.prepare(source, SN, CID, tmp_path)
    snapshot = dict(
        manifest=manifest, fingerprint=ledger_evidence.digest(ledger_evidence.encode(manifest))
    )
    original = platform.call
    reads = []

    def reply(method, path, **kwargs):
        if method == "GET" and path.endswith("/backup"):
            return dict(items=[snapshot])
        if "/files/" in path:
            reads.append(path)
            key = manifest["files"][0]["parts"][int(path.split("/")[-1])]
            local, offset = blocks[key]
            return {
                "data": base64.b64encode(
                    local.read_bytes()[offset : offset + ledger_evidence.BLOCK]
                )
            }
        result = original(method, path, **kwargs)
        if "cycle" in result:
            result["measurement_contract"] = 1
        return result

    service = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "new")
    monkeypatch.setattr(platform, "call", reply)
    monkeypatch.setattr(service, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(service, "_require", lambda permission: "tester")
    service.client = platform
    try:
        assert service._ledger("ledger_probe", dict(sn=SN))["probe"]["changed"]
        assert not reads
        restored = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert restored["recovered"] and not restored["problems"]
        assert restored["basis_digest"] == state["basis_digest"]
        with closing(FactoryStore(tmp_path / "new")) as target:
            rows = target.report_rows(SN)
            assert next(r for r in rows if r["row_key"] == "SYS-002")["verdict"] == "通过"
            assert reimage.labels(target, SN, rows)["SYS-002"] == "历史原件"
        count = len(reads)
        repeated = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert len(reads) == count and not platform.submissions
        assert repeated["basis_digest"] == restored["basis_digest"]
    finally:
        service.client = None
        service.close()


def test_reboot_archive_change_and_os_replacement(tmp_path):
    with closing(FactoryStore(tmp_path / "desk")) as store:
        ledger_sync.ensure(store)

        def bind(archive, os):
            ledger_sync._remember_archive(
                store,
                "RP-1",
                SN,
                dict(header=dict(archive_id=archive), hw_fingerprint="board", os_instance_id=os),
            )

        bind("1", "original")
        with store.db:
            reimage.record(store, SN, "RP-1", "SYS-001", "f" * 64)
        bind("2", "original")
        old = ledger_sync.core.instance_tag(SN, ledger_sync.robot_archive(store, SN))
        assert reimage.acquisitions(store, SN, CID)[0]["instance"] == old
        bind("3", "replacement")
        new = ledger_sync.core.instance_tag(SN, ledger_sync.robot_archive(store, SN))
        assert new != old
        state = dict(
            sn=SN,
            cycle_id=CID,
            board_batch="f" * 64,
            wireless_review=dict(scope="matched"),
            reimage_instance=new,
            rows=[],
        )
        reimage.describe(store, state, [])
        assert len(state["retest"]) == 2
        with pytest.raises(ValueError), store.db:
            reimage.import_tags(
                store,
                SN,
                CID,
                [
                    dict(
                        tables=dict(board_assessments=[dict(sha256="f" * 64)]),
                        acquisitions=[dict(code="SYS-001", reference="f" * 64, instance=new)],
                    )
                ],
            )
