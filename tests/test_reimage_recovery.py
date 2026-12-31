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
        assert not state["retest"] and not state.get("reimage_blocker")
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


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "not_supported",
        "batch",
        "corrupt",
        "conflict",
        "wrong_robot",
        "revoked",
        "cancelled",
    ],
)
def test_authorized_local_backup_is_independent_of_historical_reads(tmp_path, monkeypatch, fault):
    from rp1_monitor.factory_bridge import BridgeError

    platform = LedgerPlatform(unified=True)
    platform.base_url = "https://factory.invalid"
    with closing(FactoryStore(tmp_path / "desk")) as source:
        source.set_model_dof(SN, 28)
        source.manual_preview = (SN, "RP-1", "ros2")
        source.save_light_observation(SN, True)
        ledger_sync.ensure(source)
        manifest, _ = ledger_evidence.prepare(source, SN, CID, tmp_path)
        assert manifest["robot_id"] == "RP-1"
    original = platform.call
    snapshots, reads = [], []
    broken = True

    def reply(method, path, **kwargs):
        if method == "GET" and path.endswith("/backup"):
            reads.append(path)
            if not broken:
                return {"items": []}
            if fault == "timeout":
                raise BridgeError("network_error", 503)
            if fault == "not_supported":
                raise BridgeError("unsupported", 405)
            if fault == "revoked":
                raise BridgeError("forbidden", 403)
            if fault == "cancelled":
                raise BridgeError("cancelled")
            if fault == "conflict":
                raise ledger_evidence.HistoryPending("同一片段 ID 的原件清单不一致")
            m = {**manifest, "robot_id": "RP-2"} if fault == "wrong_robot" else manifest
            return {
                "items": [
                    {
                        "manifest": m,
                        "fingerprint": ledger_evidence.digest(ledger_evidence.encode(m)),
                    }
                ]
            }
        if "/files/" in path:
            assert method == "GET"
            reads.append(path)
            return {"data": base64.b64encode(b"damaged")}
        if "body" in kwargs:
            kwargs["payload"] = kwargs.pop("body")
        if method == "POST" and path.endswith("/backup"):
            snapshots.append(kwargs["payload"])
        result = original(method, path, **kwargs)
        if "cycle" in result:
            result["measurement_contract"] = 1
            if fault == "batch":
                result["block_batch_contract"] = 1
        return result

    if fault == "batch":
        monkeypatch.setattr(platform, "backup_reader", True, raising=False)

        def bad_batch(*args):
            reads.append("batch")
            raise ValueError("损坏")

        monkeypatch.setattr(ledger_evidence, "prefetch", bad_batch)

    service = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "desk")
    monkeypatch.setattr(platform, "call", reply)
    monkeypatch.setattr(service, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(service, "_require", lambda permission: "tester")
    service.client = platform
    try:
        state = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert reads and state["transfer"]["uploaded"] > 0 and platform.events
        assert not state["unsent"] and not platform.submissions
        assert not state["backup"]["complete"] and state["problems"]
        if fault in ("wrong_robot", "revoked", "cancelled"):
            assert not snapshots and not platform.blocks
            return
        if fault in ("corrupt", "batch"):
            assert len(reads) > 1 and "校验失败" in state["recovery_notes"][0]
        assert platform.blocks and len(snapshots) == 1
        assert state["backup"]["fingerprint"] == ledger_evidence.digest(
            ledger_evidence.encode(snapshots[0])
        )
        assert snapshots[0]["missing"] and state["recovery_notes"]
        broken = False
        event_ids = set(platform.events)
        retry = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert retry["backup"]["complete"] and not retry["problems"]
        assert set(platform.events) == event_ids and retry["transfer"]["uploaded"] == 0
        assert not platform.submissions
    finally:
        service.client = None
        service.close()


@pytest.mark.parametrize(
    "fault", ["summary_timeout", "summary_empty", "wireless_invalid", "wireless_tie", "lost_events"]
)
def test_defer_only_affected_measurements_and_backup_other_originals(tmp_path, monkeypatch, fault):
    from rp1_monitor.factory_bridge import BridgeError

    platform = LedgerPlatform(unified=True)
    platform.base_url = "https://factory.invalid"
    with closing(FactoryStore(tmp_path / "first")) as source:
        source.set_model_dof(SN, 28)
        source.manual_preview = (SN, "RP-1", "ros2")
        source.save_light_observation(SN, True)
        ledger_sync.ensure(source)
        ledger_sync.record_local(source, SN)
        ledger_sync.sync_backend(source, platform, SN)
    earlier = dict(platform.events)
    assert len(earlier) == 1
    with closing(FactoryStore(tmp_path / "next")) as target:
        target.set_model_dof(SN, 28)
        target.manual_preview = (SN, "RP-1", "ros2")
        target.save_estop_pairing(SN, "pass")
        if fault.startswith("summary"):
            target.save_light_observation(SN, False)
        if fault == "lost_events":
            ledger_sync.sync_backend(target, platform, SN, upload=False)
            platform.events.clear()
    original = platform.call
    snapshots, attempts = [], []
    broken = True

    def reply(method, path, **kw):
        if "summary_ids=" in path and broken and fault.startswith("summary"):
            attempts.append(path)
            if fault == "summary_timeout":
                raise BridgeError("network_error", 503)
            return dict(cycle_id=CID, events=[])
        if method == "GET" and path.endswith("/backup"):
            return dict(items=[])
        if method == "POST" and path.endswith("/backup"):
            snapshots.append(kw["payload"])
        if "body" in kw:
            kw["payload"] = kw.pop("body")
        result = original(method, path, **kw)
        if "cycle" in result:
            result.update(measurement_contract=1, wireless_report_contract=1)
        return result

    def candidates(*args):
        if broken:
            if fault == "wireless_invalid":
                raise ValueError("invalid")
            tied = [
                dict(
                    record=dict(code="SYS-014", saved="2026-01-01T00:00:00Z", verdict=choice),
                    origin="local",
                )
                for choice in ("通过", "不通过")
            ]
            return tied, "matched"
        return [], "pending"

    if fault.startswith("wireless"):
        monkeypatch.setattr(ledger_sync, "_wireless_candidates", candidates)
    service = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "next")
    monkeypatch.setattr(platform, "call", reply)
    monkeypatch.setattr(service, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(service, "_require", lambda permission: "tester")
    service.client = platform
    try:
        state = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert not state["backup"]["complete"] and state["backup"]["fingerprint"]
        assert len(snapshots) == 1 and snapshots[0]["missing"] and platform.blocks
        assert {e["row_key"] for i, e in platform.events.items() if i not in earlier} == {"SYS-012"}
        if fault.startswith("summary"):
            assert attempts and "SYS-002" in snapshots[0]["missing"][0]
        if fault.startswith("wireless"):
            assert (
                state["wireless_issues"] and state["wireless_issues"][0] in snapshots[0]["missing"]
            )
        if fault == "lost_events":
            assert state["unsent"] == 1 and set(state["deferred_ids"]) == set(earlier)
            platform.events.update(earlier)
        assert not platform.submissions
        assert ledger_sync.submission_issue(state, state["backup"])
        with pytest.raises(BridgeError):
            service._ledger(
                "ledger_final_submit",
                dict(
                    sn=SN,
                    review_token=state["review_token"],
                    tester_name="李明",
                    report_uploader="王磊",
                    acknowledged_rows=[r["row_key"] for r in state["readiness"]["pending"]],
                ),
            )
        assert not platform.submissions
        broken = False
        again = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
        assert not again["unsent"] and again["backup"]["complete"], again["backup"]
        assert not platform.submissions
        assert sum(e["row_key"] == "SYS-012" for e in platform.events.values()) == 1
        if fault.startswith("summary"):
            assert sum(e["row_key"] == "SYS-002" for e in platform.events.values()) == 2
    finally:
        service.client = None
        service.close()


def test_hash_only_board_event_defers_siblings_and_dependents():
    def event(key, uid, parents=(), missing=False):
        return dict(
            event_id=uid,
            row_key=key,
            parents=parents,
            evidence=["assessment"],
            summary=None if missing else {"entry": {}},
            summary_sha256="a" * 64,
        )

    child = next(key for key in ledger_sync.core.BOARD_GROUP if key != "SYS-001")
    events = [
        event(child, "one", missing=True),
        event("SYS-001", "two"),
        event("SYS-004", "three", ("two",)),
        event("SYS-012", "four"),
    ]
    assert ledger_sync._deferred_events(events) == {"one", "two", "three"}


def test_item_size_limit_keeps_independent_entries_and_preserves_original():
    from rp1_monitor import factory_ledger as core
    from rp1_monitor.robot_result_sync import _bounded_entries

    keys = [
        "SYS-001",
        next(k for k in core.BOARD_GROUP if k != "SYS-001"),
        "SYS-003",
        "SYS-004",
        "SYS-010/walking",
        "SYS-010",
        "SYS-009",
    ]
    entries = [
        dict(row_key=key, row={"notes": "测" * (700000 if i in (1, 2, 4) else 2)})
        for i, key in enumerate(keys)
    ]
    reasons = []
    retained = _bounded_entries(entries, reasons)
    assert [e["row_key"] for e in retained] == ["SYS-004", "SYS-009"]
    assert len(reasons) == 3 and len(entries[2]["row"]["notes"]) == 700000
    with pytest.raises(ValueError, match="超过台账单项"):
        _bounded_entries(entries, None)
