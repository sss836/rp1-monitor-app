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


@pytest.mark.parametrize("contract", [None, True, "1", 1.0, 2, 1])
def test_extended_checks_not_sent_to_legacy_parser_and_frozen_in_new_receipt(lab, station, monkeypatch, contract):
    from test_head_function_wifi import WIFI_BAD, append, complete

    from rp1_monitor.desktop_ledger import head_backup_notice

    api, _ = lab
    original = api.call

    def supported(method, path, **kwargs):
        reply = original(method, path, **kwargs)
        if "cycle" in reply:
            reply.update(interactive_head_report_contract=1, interactive_head_checks_contract=contract,
                         submission_preflight_contract=1)
        return reply

    monkeypatch.setattr(api, "call", supported)
    api.interactive_head_backup_contract = 1
    complete(station)
    state = ledger.sync_backend(station, api, SN)
    local = evidence.items(station, SN)
    backup = evidence.sync(station, api, SN, state, "tester")
    assert backup["complete"] and backup["tables_digest"] == evidence.digest(evidence.encode(local))
    expected = type(contract) is int and contract == 1
    assert ledger.supports_head_checks(state) == expected
    assert ("interactive_head_checks_contract" in ledger.review_basis(state)) == expected
    assert not api.submissions
    if not expected:
        assert backup["head_scope"] == "workstation" and "head_review" not in backup
        assert set(facts(api)["tables"]) == V1
        assert "未上传平台" in head_backup_notice(backup)
        assert len(evidence.items(station, SN)["interactive_head_records"]) == 7
        return
    assert backup["head_scope"] == "platform" and facts(api)["tables"] == local
    assert "SYS-014 头板 Wi-Fi 通过" in head_backup_notice(backup)
    review = backup["head_review"]
    assert review == dict(schema=2, cycle_id=CYCLE, count=7, mode="quick", status="通过",
                          checks=dict.fromkeys(("versions", "network", "gamepad", "quick", "yaw", "pitch", "head_wifi"), "通过"))
    item = dict(review, fingerprint=backup["fingerprint"], sha256="a" * 64)
    assert ledger._check_head_summary(dict(head_summary=item), review, backup["fingerprint"]) == item
    append(station, "head_wifi", WIFI_BAD)
    updated = ledger.sync_backend(station, api, SN)
    again = evidence.sync(station, api, SN, updated, "tester")
    assert backup["fingerprint"] != again["fingerprint"]
    assert ledger.review_basis(updated) != ledger.review_basis(state)
    assert again["head_review"]["checks"]["head_wifi"] == "需复测"
    assert again["head_review"]["status"] == "通过"  # SYS-016 excludes the separate SYS-014
    assert updated["head_gate"]["status"] == "不通过"
    with pytest.raises(ledger.LedgerSyncError):
        forged = dict(item, count=8, fingerprint=again["fingerprint"])
        ledger._check_head_summary(dict(head_summary=forged), again["head_review"], again["fingerprint"])


def test_extended_preflight_rejects_stale_axes_and_wifi_before_submission(station):
    from types import SimpleNamespace

    from test_head_function_wifi import complete

    complete(station)
    review = head.report_review(head.current(station, SN), extended=True)
    current = dict(sn=SN, cycle_id=CYCLE, submission_preflight_contract=1, model="28轴",
                   overall_if_submitted="通过", selection_digest="d" * 64)
    body = dict(basis_digest="e" * 64, event_count=42, backup_fingerprint="a" * 64)
    links = {key: dict(measurement_id=char * 64, saved="2026-12-31T07:04:00Z", verdict="通过", origin="local")
             for key, char in (("SYS-014", "b"), ("SYS-015", "c"))}
    body.update(wireless_digest="d" * 64,
                wireless_records=[dict(record=dict(link, code=code, image="current"), origin="local")
                                  for code, link in links.items()])
    item = dict(review, fingerprint=body["backup_fingerprint"], sha256="b" * 64)
    plan = dict(body, wireless_links=links, state="READY", model="28轴", cycle_id=CYCLE, overall="通过",
                selection_digest=current["selection_digest"], plan_digest="c" * 64, head_summary=item)

    def request(method, path, payload):
        assert method == "POST" and path.endswith("/cycles/1/submission-preflight") and payload == body
        return plan

    client = SimpleNamespace(call=request)
    post = dict(body)
    assert ledger._check_submission_plan(client, current, 1, post, review) == item
    assert post["plan_digest"] == plan["plan_digest"]
    for code in links:
        for invalid in ({"reason": "未关联"}, dict(links[code], verdict="不通过"),
                        dict(links[code], origin="archive", measurement_id="a" * 64)):
            plan["wireless_links"] = {**links, code: invalid}
            failed = dict(body)
            with pytest.raises(ledger.LedgerSyncError, match=code):
                ledger._check_submission_plan(client, current, 1, failed, review)
            assert "plan_digest" not in failed
    plan["wireless_links"] = links
    for key in ("versions", "network", "gamepad", "quick", "yaw", "pitch", "head_wifi"):
        plan["head_summary"] = dict(item, checks={**review["checks"], key: "未测试"})
        with pytest.raises(ledger.LedgerSyncError):
            ledger._check_submission_plan(client, current, 1, dict(body), review)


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
