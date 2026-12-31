"""Protocol tests with synthetic samples only. No robot, server or notifications."""

import json
from contextlib import closing

import pytest
from gamepad_fixtures import failing_pad, passing_pad
from test_interactive_head import CYCLE, ROBOT, SN, VERSIONS
from test_ledger_sync import CONTEXT, Robot, sync_desk
from test_ledger_sync import SN as ROBOT_SN
from test_ledger_sync import desks as desks
from test_merge_controller import lab as lab

from rp1_monitor import head_sync
from rp1_monitor import interactive_head as head
from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor.factory_store import FactoryStore

# The strict table set of the original manufacturing backup v1 API.
V1 = set("""sn_models manual_sample_origin board_snapshots board_evidence board_assessments
calibration_checks light_observations calibration_confirmations wifi_tests dexhand_checks
estop_pairing_checks functional_checks soc_observations segments attachments results
report_source_history report_edit_history robot_result_cache report_edits
robot_sample_binding dexhand_capture_hashes""".split())


@pytest.fixture
def station(tmp_path):
    with closing(FactoryStore(tmp_path / "station")) as store:
        ledger.ensure(store)
        store.set_model_dof(SN, 28, interactive_head=True)
        store.manual_preview = (SN, ROBOT, "ros2")
        store.save_light_observation(SN, True)
        ledger.record_local(store, SN)
        head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, passing_pad())
        yield store


def facts(api):
    manifest = api.backups[-1]["manifest"]
    info = next(f for f in manifest["files"] if f["kind"] == "facts")
    data = b"".join(api.blocks[key] for key in info["parts"])
    assert len(data) == info["size"] and evidence.digest(data) == info["sha256"]
    return json.loads(data)


@pytest.mark.parametrize("contract", [None, False, True, 1.0, "1", 2])
def test_v1_body_backup_keeps_local_head_and_full_staleness_guard(lab, station, contract):
    api, _ = lab
    api.interactive_head_backup_contract = contract
    state = ledger.sync_backend(station, api, SN)
    local = evidence.items(station, SN)
    assert not ledger.supports_head_backup(state)
    result = evidence.sync(station, api, SN, state, "tester", checked=[])
    assert result["complete"] and result["head_scope"] == "workstation"
    assert result["tables_digest"] == evidence.digest(evidence.encode(local))
    assert facts(api)["tables"] == {k: local[k] for k in V1}
    assert all(row["row_key"] != "SYS-016" for row in facts(api)["rows"])
    assert evidence.items(station, SN) == local
    assert not evidence.automatic(station, api, SN, state, "tester")
    # A later retest on just the head still invalidates the human-reviewed snapshot.
    head.save_gamepad(station, SN, ROBOT, CYCLE, VERSIONS, failing_pad())
    with pytest.raises(ledger.LedgerSyncError) as failure:
        ledger.final_submit(
            station, api, SN, expected=ledger.review_basis(state), backup=result,
            acknowledged=[r["row_key"] for r in state["readiness"]["pending"]],
            tester="张三", uploader="李四", owner="tester",
        )
    assert failure.value.code == "ledger_basis_stale" and not api.submissions
    repeated = evidence.sync(station, api, SN, state, "tester")
    assert repeated["complete"] and repeated["fingerprint"] == result["fingerprint"]
    assert repeated["tables_digest"] != result["tables_digest"]
    assert head.current(station, SN)["checks"]["gamepad"]["result"] == "fail"


def test_head_change_during_v1_backup_requires_resync(lab, station, monkeypatch):
    api, _ = lab
    state = ledger.sync_backend(station, api, SN)
    original = api.call

    def retest(method, path, **kwargs):
        response = original(method, path, **kwargs)
        if method == "POST" and path.endswith("/backup"):
            head.save_gamepad(station, SN, ROBOT, CYCLE, VERSIONS, failing_pad())
        return response

    monkeypatch.setattr(api, "call", retest)
    result = evidence.sync(station, api, SN, state, "tester", checked=[])
    assert not result["complete"] and "同步期间有本机新记录" in result["missing"][0]
    assert ledger.submission_issue(state, result) and not api.submissions


def test_v1_head_only_does_not_create_empty_body_backup(lab, tmp_path):
    api, _ = lab
    with closing(FactoryStore(tmp_path / "head_only")) as store:
        ledger.ensure(store)
        store.set_model_dof(SN, 28, interactive_head=True)
        head.save_gamepad(store, SN, ROBOT, CYCLE, VERSIONS, failing_pad())
        state = ledger.sync_backend(store, api, SN)
        result = evidence.sync(store, api, SN, state, "tester")
        assert not result["complete"] and "本机只有摘要" in result["missing"][0]
        assert result["head_scope"] == "workstation" and not api.backups
        assert head.current(store, SN)["checks"]["gamepad"]["result"] == "fail"


def test_extension_upgrade_preserves_corrected_history_and_changes_review(lab, station):
    api, _ = lab
    old = "SYNTH-OLD"
    station.set_model_dof(old, 28, interactive_head=True)
    head.save_versions(station, old, ROBOT, old + "#1", VERSIONS)
    with station.lock, station.db:
        station.db.execute("INSERT INTO sn_corrections VALUES(?,?,?,?)", (old, SN, ROBOT, "fixture"))
    previous = evidence.items(station, old)
    state = ledger.sync_backend(station, api, SN)
    first = evidence.sync(station, api, SN, state, "tester")
    assert first["complete"] and first["head_scope"] == "workstation"
    assert facts(api)["sn_history"][0]["tables"] == {k: previous[k] for k in V1}
    api.interactive_head_backup_contract = 1
    upgraded = ledger.sync_backend(station, api, SN)
    assert ledger.review_basis(upgraded) != ledger.review_basis(state)
    second = evidence.sync(station, api, SN, upgraded, "tester")
    assert second["complete"] and second["head_scope"] == "platform"
    assert second["fingerprint"] != first["fingerprint"]
    assert second["tables_digest"] == first["tables_digest"]
    assert facts(api)["sn_history"][0]["tables"] == previous == evidence.items(station, old)
    assert facts(api)["tables"] == evidence.items(station, SN)
    assert len(api.backups) == 2 and not api.submissions


@pytest.mark.parametrize("robot_first", [True, False])
def test_v1_and_rk_archive_can_be_restored_in_either_order(
    lab, desks, tmp_path, monkeypatch, robot_first
):
    api, _ = lab
    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    robot_id = CONTEXT["robot_id"]
    first.set_model_dof(ROBOT_SN, 28, interactive_head=True)
    first.manual_preview = (ROBOT_SN, robot_id, "ros2")
    first.save_light_observation(ROBOT_SN, True)
    for pad in (passing_pad(), failing_pad()):
        head.save_gamepad(first, ROBOT_SN, robot_id, ROBOT_SN + "#1", VERSIONS, pad)
    assert sync_desk(first, robot)["ledger"]["head_count"] == 2
    state = ledger.sync_backend(first, api, ROBOT_SN)
    result = evidence.sync(first, api, ROBOT_SN, state, "first")
    assert result["complete"] and result["head_scope"] == "workstation"
    assert set(facts(api)["tables"]) == V1
    if robot_first:
        assert sync_desk(second, robot)["ledger"]["head_imported"] == 2
    evidence.restore(second, api, ROBOT_SN, 1, "second")
    if not robot_first:
        assert not head.current(second, ROBOT_SN)["history"]
        assert sync_desk(second, robot)["ledger"]["head_imported"] == 2
    assert sync_desk(second, robot)["ledger"]["head_imported"] == 0
    assert "已确认 2 条" in head_sync.archive_status(second, ROBOT_SN)
    assert head.current(first, ROBOT_SN) == head.current(second, ROBOT_SN)
    assert head.current(second, ROBOT_SN)["checks"]["gamepad"]["result"] == "fail"
    assert second.model_label(ROBOT_SN) == "28轴＋交互头"
    assert evidence.items(second, ROBOT_SN)["light_observations"] == facts(api)["tables"]["light_observations"]
    assert not api.submissions


@pytest.mark.parametrize("contract", [None, True, False, 1.0, "1", 2, 1])
def test_formal_scope_requires_both_explicit_contracts(lab, station, monkeypatch, contract):
    api, _ = lab
    base_call = api.call

    def supported(method, path, **kwargs):
        reply = base_call(method, path, **kwargs)
        if "cycle" in reply:
            reply.update(interactive_head_report_contract=contract)
        return reply

    monkeypatch.setattr(api, "call", supported)
    assert not ledger.supports_head_report(ledger.sync_backend(station, api, SN))
    api.interactive_head_backup_contract = 1
    state = ledger.sync_backend(station, api, SN)
    backup = evidence.sync(station, api, SN, state, "tester")
    assert backup["complete"] and backup["head_scope"] == "platform"
    assert ("head_review" in backup) == (type(contract) is int and contract == 1)
    assert ("interactive_head_report_contract" in ledger.review_basis(state)) == ("head_review" in backup)
    if "head_review" in backup:
        review = backup["head_review"]
        assert review["count"] == 1 and review["checks"]["gamepad"] == "通过"
        assert review["checks"]["quick"] == "未测试" and review["status"] == "未完成"
        assert review["mode"] == "full"


def test_explicit_review_required_for_summary_and_receipt(station):
    review = head.report_review(head.current(station, SN))
    item = dict(review, fingerprint="a" * 64, sha256="b" * 64)
    check = ledger._check_head_summary
    assert check(dict(head_summary=item), review, "a" * 64) == item
    for field, wrong in (("schema", True), ("schema", 2), ("mode", "quick"),
                         ("count", True), ("count", 0), ("fingerprint", "b" * 64),
                         ("cycle_id", SN + "#2"), ("status", "通过"), ("checks", {}), ("sha256", "?")):
        with pytest.raises(ledger.LedgerSyncError):
            check(dict(head_summary={**item, field: wrong}), review, "a" * 64)
    with pytest.raises(ledger.LedgerSyncError):
        check({}, review, "a" * 64)
    with pytest.raises(ledger.LedgerSyncError):
        check(dict(head_summary=item), None, "a" * 64)
    assert check({}, None, "a" * 64) is None


def test_ordinary_variant_does_not_inherit_a_stale_marker_or_corrected_sn(lab, tmp_path):
    api, _ = lab
    api.interactive_head_backup_contract = 1
    with closing(FactoryStore(tmp_path / "plain")) as store:
        ledger.ensure(store)
        store.manual_preview = (SN, ROBOT, "ros2")
        store.set_model_dof(SN, 28, interactive_head=True)
        store.save_light_observation(SN, True)
        marker = evidence.items(store, SN)
        store.set_model_dof(SN, 28, interactive_head=False)
        ordinary = evidence.items(store, SN)
        old = "SYNTH-CORRECTED"
        store.set_model_dof(old, 28, interactive_head=True)
        head.save_versions(store, old, ROBOT, old + "#1", VERSIONS)
        with store.lock, store.db:
            store.db.execute("INSERT INTO sn_corrections VALUES(?,?,?,?)", (old, SN, ROBOT, "fixture"))
        ledger.record_local(store, SN)
        state = ledger.sync_backend(store, api, SN)
        result = evidence.sync(store, api, SN, state, "tester")
        assert result["complete"] and "head_scope" not in result and "head_review" not in result
        assert "sn_interactive_heads" not in facts(api)["tables"]
        assert len(facts(api)["sn_history"][0]["tables"]["interactive_head_records"]) == 1
        assert not evidence.combine([marker, ordinary])["sn_interactive_heads"]
        assert evidence.combine([ordinary, marker])["sn_interactive_heads"] == [{"sn": SN}]
        assert marker["sn_interactive_heads"] == [{"sn": SN}]
        assert not store.has_interactive_head(SN)
