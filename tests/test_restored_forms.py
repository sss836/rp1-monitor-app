"""A restored form must not manufacture a new measurement or hide a real mismatch."""

from contextlib import closing
from copy import deepcopy

import pytest
from test_dexhand import replay
from test_hand_qualification import qualified
from test_robot_result_sync import Robot

from rp1_monitor import desktop_hand_state as hands
from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor import robot_result_sync as sync
from rp1_monitor.factory_result_summary import report_rows
from rp1_monitor.factory_store import FactoryStore

PARENT = "SYS-013"


def hand_events(store, robot):
    return {entry["row_key"]: entry for entry in sync._entries(store, robot.sn, robot.robot)
            if entry["row_key"].startswith(PARENT)}


def sample_pair(store, robot, schema):
    store.set_model_dof(robot.sn, 28)
    store.save_report_edits("", [], station_id="origin")
    robot.sync(store)
    for i, side in enumerate(("left", "right")):
        raw = qualified(robot.sn, side) if schema == 2 else replay(side)
        raw.update(started_at=f"2026-12-09T00:0{i}:00+00:00", ended_at=f"2026-12-09T00:0{i}:12+00:00")
        assert store.save_dexhand(robot.sn, robot.robot, "ros2", raw)["verdict"] == "通过"
    robot.sync(store)
    assert {PARENT, PARENT + "/left", PARENT + "/right"} == set(robot.records)
    return evidence.items(store, robot.sn)


def mirror(store, robot, station):
    store.save_report_edits("", [], station_id=station)
    store.set_model_dof(robot.sn, 28)
    robot.sync(store)
    cid = robot.sn + "#1"
    ledger.remember_cycle(store, robot.sn, cid, "SUBMITTED")
    ledger.save_events(store, [ledger.from_v1(e, cid) for e in robot.records.values()], on_backend=True)
    return cid


@pytest.mark.parametrize("schema", [1, 2])
@pytest.mark.parametrize("station", ["origin", "", "desk-02", "desktop-automatic"])
def test_repeated_merge_from_another_station_is_not_a_retest(tmp_path, schema, station):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "source")) as source, closing(FactoryStore(tmp_path / "copy")) as desk:
        group = sample_pair(source, robot, schema)
        cid = mirror(desk, robot, station)
        original = deepcopy(robot.records)
        events = ledger.local_events(desk, robot.sn, cid)
        assert len(events) == 3
        assert not hands.latest(desk, robot.sn)
        for label in (station, "again", "origin", ""):
            desk.save_report_edits("", [], station_id=label)
            assert evidence.merge(desk, robot.sn, [group, group], {}, cid=cid) == []
            assert hand_events(desk, robot) == original
            ledger.record_local(desk, robot.sn)
            assert ledger.local_events(desk, robot.sn, cid) == events
            assert not ledger.local_events(desk, robot.sn, cid, where=" AND on_backend=0")
            assert len(desk.dexhand_history(robot.sn)) == 2
        writes = len(robot.writes)
        robot.sync(desk)
        assert robot.records == original and len(robot.writes) == writes
        assert evidence.items(source, robot.sn)["dexhand_checks"] == group["dexhand_checks"]


@pytest.mark.parametrize("field,change", [
    ("robot_id", "ANOTHER"), ("sample_id", "ANOTHER-SN"), ("model_dof", 24), ("verdict", "不通过"),
    ("operator", "另一人"), ("notes", "不同记录"), ("row_key", "SYS-008"),
    ("actual_result", "另一结论"), ("tested_at", "2026-12-09T00:01:13+00:00"),
    ("source_kind", "human"), ("criterion", "不同条件"),
])
def test_station_alias_requires_full_identity_and_verdict(tmp_path, field, change):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "a")) as source:
        sample_pair(source, robot, 1)
        original = robot.records[PARENT]
        local = deepcopy(original)
        local["row"].update(station_id="next")
        local["record_id"] = sync._record_id(local["observed_at"], local["row"])
        assert sync._matches_original(local, original)
        local["row"][field] = change
        local["record_id"] = sync._record_id(local["observed_at"], local["row"])
        assert not sync._matches_original(local, original)


@pytest.mark.parametrize("change", ["missing", "same-side", "policy", "cycle", "device", "reason", "id",
                                    "not-real", "hash", "source", "child", "manual", "cache-id", "local-id"])
def test_parent_copy_requires_verified_pair_and_children(tmp_path, change):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "a")) as store:
        sn = robot.sn
        sample_pair(store, robot, 1)
        row = next(r for r in report_rows(store, sn, include_robot_inputs=True) if r["row_key"] == PARENT)
        inputs = row["_robot_inputs"]
        local, remote = deepcopy(robot.records[PARENT]), robot.records[PARENT]
        assert sync._restored_form(store, sn, row, inputs, local, remote)
        if change == "missing":
            inputs.pop()
        elif change == "same-side":
            inputs[0] = inputs[1]
        elif change == "policy":
            hands.cache_policy(store, sn, {"rules": {"left": {}}, "installations": {}})
        elif change == "cycle":
            inputs[0]["cycle_id"] = sn + "#2"
        elif change == "device":
            hands._set(store, "hand-seen:" + sn + ":left", dict(robot_id=robot.robot, device={"serial": "NEW"}))
        elif change == "reason":
            inputs[0]["reason"] = "另一次测试"
        elif change == "id":
            inputs[0]["id"] = "not-original"
        elif change == "not-real":
            inputs[0]["source_kind"] = "simulated"
        elif change == "hash":
            with store.db:
                store.db.execute("UPDATE dexhand_capture_hashes SET sha256=?", ("0" * 64,))
            with pytest.raises(ValueError, match="散列"):
                sync._restored_form(store, sn, row, inputs, local, remote)
            return
        elif change == "source":
            with store.db:
                store.db.execute("UPDATE dexhand_checks SET robot_id='OTHER'")
        elif change == "child":
            with store.db:
                store.db.execute("DELETE FROM robot_result_cache WHERE row_key='SYS-013/left'")
        elif change == "manual":
            row["edited"] = True
        elif change == "cache-id":
            remote["record_id"] = "f" * 64
        elif change == "local-id":
            local["record_id"] = "0" * 64
        assert not sync._restored_form(store, sn, row, inputs, local, remote)


@pytest.mark.parametrize("failure", ["corrupt", "mismatched-sn", "mismatched-id"])
def test_invalid_source_rolls_back_existing_mirror(tmp_path, failure):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "source")) as source, closing(FactoryStore(tmp_path / "copy")) as desk:
        group = sample_pair(source, robot, 2)
        cid = mirror(desk, robot, "other")
        before = evidence.items(desk, robot.sn)
        if failure == "corrupt":
            group["dexhand_capture_hashes"][0]["sha256"] = "b" * 64
        elif failure == "mismatched-sn":
            group["dexhand_checks"][0]["sn"] = "OTHER"
        elif failure == "mismatched-id":
            group["robot_result_cache"][0]["record_id"] = "e" * 64
        with pytest.raises(ValueError):
            evidence.merge(desk, robot.sn, [group], {}, cid=cid)
        assert evidence.items(desk, robot.sn) == before
        assert not hands.latest(desk, robot.sn)


def test_later_failed_hand_is_not_deduplicated(tmp_path):
    robot = Robot()
    with closing(FactoryStore(tmp_path)) as store:
        sample_pair(store, robot, 1)
        old = deepcopy(robot.records)
        raw = replay("right", stopped_axis=3)
        raw.update(started_at="2026-12-10T09:05:00+00:00", ended_at="2026-12-10T09:05:12+00:00")
        receipt = store.save_dexhand(robot.sn, robot.robot, "ros2", raw)
        assert receipt["verdict"] != "通过"
        new = hand_events(store, robot)
        assert new[PARENT]["record_id"] != old[PARENT]["record_id"]
        assert new[PARENT]["row"]["verdict"] != "通过"
        assert new[PARENT + "/left"] == old[PARENT + "/left"]
        assert new[PARENT + "/right"]["row"]["verdict"] == receipt["verdict"]
        assert len(store.dexhand_history(robot.sn)) == 3


@pytest.mark.parametrize("tamper", ["older-id", "newer-id", "child", "corrupt-summary"])
def test_equal_time_different_hands_cannot_be_chosen_by_record_id(tmp_path, tamper):
    # Both orderings of the SHA-256 tie break must keep the local copy on a real conflict.
    robot = Robot()
    with closing(FactoryStore(tmp_path / "a")) as source, closing(FactoryStore(tmp_path / "b")) as desk:
        group = sample_pair(source, robot, 1)
        group["robot_result_cache"] = []
        parent = robot.records[PARENT]
        original_id = parent["record_id"]
        if tamper in {"newer-id", "older-id"}:
            for i in range(1000):
                parent["row"]["actual_result"] = f"另一份同时刻的摘要 {i}"
                parent["record_id"] = sync._record_id(parent["observed_at"], parent["row"])
                if (parent["record_id"] > original_id) == (tamper == "newer-id"):
                    break
            else:
                pytest.fail("fixture did not obtain both orderings")
        elif tamper == "child":
            child = robot.records[PARENT + "/left"]
            child["row"]["actual_result"] = "与实测不符"
            child["record_id"] = sync._record_id(child["observed_at"], child["row"])
        else:
            parent["record_id"] = "f"*64
        cid = mirror(desk, robot, "origin")
        before = evidence.items(desk, robot.sn)
        with pytest.raises(evidence.HistoryPending, match="SYS-013") as raised:
            evidence.merge(desk, robot.sn, [group], {}, cid=cid)
        assert PARENT in raised.value.differences
        assert evidence.items(desk, robot.sn) == before
        assert not hands.latest(desk, robot.sn)


def save_operator_results(robot, store, *, passed):
    sn = robot.sn
    outcome = "pass" if passed else "fail"
    store.save_light_observation(sn, passed)
    store.save_calibration_confirmation(sn, passed)
    store.save_result(sn, 2, outcome, "隔离测试")
    store.save_result(sn, 3, outcome, "隔离测试")
    store.save_functional_check(sn, "remote_estop", outcome, "隔离测试")
    store.save_functional_check(sn, "battery_hot_swap", outcome, "隔离测试")
    store.save_estop_pairing(sn, outcome)


@pytest.mark.parametrize("passed", [False, True])
def test_operator_originals_survive_repeated_station_changes_and_real_retests(tmp_path, passed):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "source")) as first, closing(FactoryStore(tmp_path / "copy")) as desk:
        sn = robot.sn
        first.set_model_dof(sn, 28)
        first.save_report_edits("", [], station_id="origin")
        robot.sync(first)
        save_operator_results(robot, first, passed=passed)
        robot.sync(first)
        cache = deepcopy(robot.records)
        assert set(cache) == {"SYS-002", "SYS-005", "SYS-006", "SYS-007", "SYS-008", "SYS-012"}
        cid = mirror(desk, robot, "")
        originals = evidence.items(first, sn)
        original_events = ledger.local_events(desk, sn, cid)
        for station in ("", "new-a", "origin", "new-b"):
            desk.save_report_edits("", [], station_id=station)
            assert not evidence.merge(desk, sn, [originals, originals], {}, cid=cid)
            assert {e["row_key"]: e for e in sync._entries(desk, sn, robot.robot)} == cache
            assert not ledger.record_local(desk, sn)
            assert ledger.local_events(desk, sn, cid) == original_events
        save_operator_results(robot, desk, passed=not passed)
        new = {e["row_key"]: e for e in sync._entries(desk, sn, robot.robot)}
        assert set(cache) == set(new)
        for key in cache:
            assert new[key]["row"]["verdict"] != cache[key]["row"]["verdict"]
            assert new[key]["observed_at"] > cache[key]["observed_at"]
            assert new[key]["record_id"] != cache[key]["record_id"]
            assert new[key]["row"]["station_id"] == "new-b"


@pytest.mark.parametrize("key", ["SYS-002", "SYS-005", "SYS-006", "SYS-007", "SYS-008", "SYS-012"])
def test_operator_originals_reject_ambiguous_or_linked_evidence(tmp_path, key):
    robot = Robot()
    with closing(FactoryStore(tmp_path)) as store:
        sn = robot.sn
        store.set_model_dof(sn, 28)
        robot.sync(store)
        save_operator_results(robot, store, passed=True)
        row = next(r for r in report_rows(store, sn, include_robot_inputs=True) if r["row_key"] == key)
        inputs = deepcopy(row["_robot_inputs"])
        entry = row["_robot_candidate"]
        assert sync._restored_form(store, sn, row, inputs, entry, entry)
        assert not sync._restored_form(store, sn, dict(row, edited=True), inputs, entry, entry)
        head = next(x for x in reversed(inputs) if isinstance(x, dict))
        head["sn"] = "OTHER"
        assert not sync._restored_form(store, sn, row, inputs, entry, entry)
        head["sn"] = sn
        if key == "SYS-008":
            inputs[1].append({"observation_id": "independent"})
            assert not sync._restored_form(store, sn, row, inputs, entry, entry)
            inputs[1].clear()
            head["soc_observation_ids"] = ["independent"]
        elif key == "SYS-007":
            head["segment_ids"] = ["another"]
        elif key == "SYS-002":
            head["source"] = "unknown"
        elif key == "SYS-012":
            head["kind"] = "battery_hot_swap"
        else:
            head.pop("result_id")
        assert not sync._restored_form(store, sn, row, inputs, entry, entry)


def test_no_extra_decisions_when_opening_an_original_running_exemption(tmp_path):
    robot = Robot()
    key = "SYS-010/running"
    with closing(FactoryStore(tmp_path / "copy")) as desk:
        sn = robot.sn
        desk.set_model_dof(sn, 28)
        desk.save_report_edits("", [], station_id="A")
        robot.sync(desk)
        row = next(r for r in report_rows(desk, sn) if r["row_key"] == key)
        edit = dict(row_key=key, source_token=row["source_token"], fields={"verdict": "不适用"}, reason="原件核对")
        desk.save_report_edits(sn, [edit], station_id="A")
        robot.sync(desk)
        old = deepcopy(robot.records[key])
        original_edits = evidence.items(desk, sn)["report_edit_history"]
        cid = mirror(desk, robot, "B")
        assert original_edits and len(ledger.local_events(desk, sn, cid)) == 1
        for station in ["A", "", "B", "C", "new", "old", "01", "02"]:
            desk.save_report_edits("", [], station_id=station)
            assert not ledger.record_local(desk, sn)
            assert all(e == old for e in sync._entries(desk, sn, robot.robot) if e["row_key"] == key)
        assert evidence.items(desk, sn)["report_edit_history"] == original_edits
        assert len(ledger.local_events(desk, sn, cid)) == 1


def _soc_record(store, robot, soc):
    from datetime import datetime, timezone
    from pathlib import Path
    from uuid import uuid4

    stamp = datetime.now(timezone.utc).isoformat()
    reading = dict(robot_id=robot.robot, session_id=str(uuid4()), source_kind="ros2", soc=soc,
                   sampled_at=stamp, received_at=stamp, event="baseline", soc_age_ms=15, continuity="隔离测试")
    return store.save_soc_observation(
        robot.sn, reading, Path(sync.__file__).parent / "web/brand/logo.png"
    )


@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_linked_soc_with_an_older_independent_session_stays_in_its_origin(tmp_path, verdict):
    robot = Robot()
    sn = robot.sn
    key = "SYS-008"
    with closing(FactoryStore(tmp_path / "archive")) as archive, closing(FactoryStore(tmp_path / "copy")) as desk:
        archive.set_model_dof(sn, 28)
        robot.sync(archive)
        previous = _soc_record(archive, robot, 8)
        desk.set_model_dof(sn, 28)
        robot.sync(desk)
        linked = _soc_record(desk, robot, 61)
        desk.save_functional_check(sn, "battery_hot_swap", verdict, notes="人工判定",
                                   soc_observation_ids=[linked["observation_id"]])
        robot.sync(desk)
        original = deepcopy(robot.records[key])
        cid = mirror(desk, robot, "different")
        group = evidence.items(archive, sn)
        sha = previous["screenshot"]["sha256"]
        original_file = tmp_path / sha
        original_file.hardlink_to(archive.attachments / previous["attachment_id"])
        files = {sha: original_file}
        for station in ["different", "", "01", "02", "new", "independent", "multiple", "other"]:
            desk.save_report_edits("", [], station_id=station)
            assert not evidence.merge(desk, sn, [group], files, cid=cid)
            assert desk.soc_observations(sn) == [linked, previous]
            current = next(r for r in report_rows(desk, sn, include_robot_inputs=True) if r["row_key"] == key)
            assert current["verdict"] == original["row"]["verdict"]
            assert current["soc_summary"] == original["row"]["soc_summary"]
            assert current["actual_result"] == original["row"]["actual_result"]
            assert not ledger.record_local(desk, sn)
            assert len(ledger.local_events(desk, sn, cid)) == 1
        desk.save_functional_check(sn, "battery_hot_swap", "fail" if verdict == "pass" else "pass",
                                   notes="复测", soc_observation_ids=[linked["observation_id"]])
        assert [e["row_key"] for e in ledger.record_local(desk, sn)] == [key]
        assert len(ledger.local_events(desk, sn, cid)) == 2


@pytest.mark.parametrize("key", ["SYS-002", "SYS-005", "SYS-006", "SYS-007", "SYS-008", "SYS-012"])
@pytest.mark.parametrize("digest_order", ["high", "low"])
def test_same_time_opposite_operator_verdict_keeps_local_original(tmp_path, key, digest_order):
    robot = Robot()
    sn = robot.sn
    with closing(FactoryStore(tmp_path / "source")) as first, closing(FactoryStore(tmp_path / "copy")) as desk:
        first.set_model_dof(sn, 28)
        first.save_report_edits("", [], station_id="source")
        robot.sync(first)
        save_operator_results(robot, first, passed=False)
        robot.sync(first)
        group = evidence.items(first, sn)
        group["robot_result_cache"] = []
        other = robot.records[key]
        digest = other["record_id"]
        other["row"]["verdict"] = "通过"
        for n in range(4096):
            other["row"]["notes"] = f"另一份摘要 {n}"
            other["record_id"] = sync._record_id(other["observed_at"], other["row"])
            if (other["record_id"] > digest) == (digest_order == "high"):
                break
        else:
            pytest.fail("could not order the two artificial receipts")
        cid = mirror(desk, robot, "source")
        before = evidence.items(desk, sn)
        with pytest.raises(evidence.HistoryPending, match=key) as raised:
            evidence.merge(desk, sn, [group], {}, cid=cid)
        assert key in raised.value.differences
        assert evidence.items(desk, sn) == before


@pytest.mark.parametrize("problem", ["changed", "corrupt-id", "wrong-sn", "same-session", "recent",
                                     "duplicate", "missing", "foreign", "edited", "relinked"])
def test_hot_swap_does_not_inherit_an_unproven_history(tmp_path, problem):
    from rp1_monitor.factory_result_summary import functional_result

    robot = Robot()
    sn = robot.sn
    key = "SYS-008"
    with closing(FactoryStore(tmp_path / "copy")) as store:
        store.set_model_dof(sn, 28)
        robot.sync(store)
        active = _soc_record(store, robot, 61)
        check = store.save_functional_check(sn, "battery_hot_swap", "pass",
                                            soc_observation_ids=[active["observation_id"]])
        origin = next(r for r in report_rows(store, sn, include_robot_inputs=True) if r["row_key"] == key)
        previous = deepcopy(origin["_robot_candidate"])
        older = dict(active, created_at="2019-01-01T01:02:03+00:00", session_id="older",
                     observation_id="prior", soc=18)
        inputs = [check, [active, older]]
        row = dict(origin, station_id="incoming", actual_result=functional_result(check, inputs[1]))
        local = sync._entry(sn, robot.robot, 28, row, sync.entry_time(previous))
        assert sync._swap_copy(sn, row, inputs, local, previous) == "history"
        if problem == "changed":
            active["soc"] = 25
        elif problem == "corrupt-id":
            previous["record_id"] = "1" * 64
        elif problem == "wrong-sn":
            check["sn"] = "ANOTHER"
        elif problem == "same-session":
            older["session_id"] = active["session_id"]
        elif problem == "recent":
            older["created_at"] = check["observed_at"]
        elif problem == "duplicate":
            inputs[1].append(deepcopy(active))
        elif problem == "missing":
            inputs[1].remove(active)
        elif problem == "foreign":
            active["robot_id"] = "OTHER"
        elif problem == "edited":
            row["edited"] = True
        else:
            check["soc_observation_ids"] = [older["observation_id"]]
        assert sync._swap_copy(sn, row, inputs, local, previous) is None
