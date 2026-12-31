from copy import deepcopy
from types import SimpleNamespace

import pytest

from rp1_monitor import factory_ledger as core
from rp1_monitor import ledger_evidence as backup
from rp1_monitor import ledger_sync as sync


def test_plan_negotiation():
    body = dict(basis_digest="a" * 64, event_count=11, backup_fingerprint="b" * 64)
    current = dict(
        sn="A", model="24轴", cycle_id="A#1", selection_digest="c" * 64, overall_if_submitted="通过"
    )
    sync._check_submission_plan(None, current, 1, body)
    assert "plan_digest" not in body
    current["submission_preflight_contract"] = 1
    result = dict(
        body,
        state="READY",
        cycle_id="A#1",
        model="24轴",
        selection_digest="c" * 64,
        overall="通过",
        plan_digest="d" * 64,
    )
    request = SimpleNamespace(call=lambda *a, **kw: result)
    for field in result:
        original = result[field]
        result[field] = "changed"
        with pytest.raises(sync.LedgerSyncError):
            sync._check_submission_plan(request, current, 1, body)
        result[field] = original
    sync._check_submission_plan(request, current, 1, body)
    assert body["plan_digest"] == "d" * 64


@pytest.mark.parametrize(
    "change",
    [
        "other_sn",
        "other_robot",
        "same_session",
        "altered",
        "edited",
        "tied",
        "later",
        "no_stamp",
        "simulated",
        "duplicate",
        "different_ids",
        "no_links",
    ],
)
def test_unrelated_history_is_strict(change):
    stamp = "2026-12-05T00:00:00Z"
    old = dict(
        sn="S",
        robot_id="R",
        session_id="first",
        source_kind="ros2",
        observation_id="O1",
        created_at="2026-12-04T22:00:00Z",
        soc=33,
    )
    head = dict(
        sn="S",
        check_id="C",
        kind="battery_hot_swap",
        observed_at=stamp,
        soc_observation_ids=["O1"],
        segment_ids=["seg1"],
        conclusion_source="human",
        status="pass",
    )
    extra = dict(old, observation_id="O2", session_id="previous", created_at="2026-12-01T10:00:00Z")
    row = dict(sample_id="S", robot_id="R", source_kind="human")
    original = [head, [old]]
    imported = deepcopy(original)
    imported[1].append(extra)

    def check():
        return backup._older_soc_only("S", row, original, imported, core.utc_time(stamp))

    assert check()
    if change == "other_sn":
        extra["sn"] = "other"
    elif change == "other_robot":
        extra["robot_id"] = "foreign"
    elif change == "same_session":
        extra["session_id"] = "first"
    elif change == "altered":
        imported[1][0]["soc"] = 34
    elif change == "edited":
        imported[0]["status"] = "fail"
    elif change == "tied":
        extra["created_at"] = old["created_at"]
    elif change == "later":
        extra["created_at"] = stamp
    elif change == "no_stamp":
        extra.pop("created_at")
    elif change == "simulated":
        extra["source_kind"] = "simulated"
    elif change == "duplicate":
        extra["observation_id"] = "O1"
    elif change == "different_ids":
        imported[0]["soc_observation_ids"] = ["O2"]
    elif change == "no_links":
        head["soc_observation_ids"] = imported[0]["soc_observation_ids"] = []
    assert not check()
