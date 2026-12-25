"""Verify history with disposable stores. Never contact a station or submit a real report."""

from contextlib import closing
from copy import deepcopy

import pytest
from test_ledger_sync import SN, entry
from test_merge_controller import lab as lab

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor import robot_result_sync as results
from rp1_monitor import sn_correction as serial
from rp1_monitor.factory_store import FactoryStore

TARGET = "RP-OFFICIAL"


@pytest.fixture
def setup_history(tmp_path):
    with closing(FactoryStore(tmp_path / "desk")) as store:
        ledger.ensure(store)
        store.set_model_dof(TARGET, 28)
        store.set_model_dof(SN, 28)
        old = [ledger.from_v1(entry("SYS-002", "light", "通过", kind="ros2"), SN + "#1")]
        copies = serial.project_originals(old, SN, TARGET, "RP-1", "28轴")
        ledger.remember_cycle(store, TARGET, TARGET + "#1", "OPEN")
        ledger.save_events(store, copies, on_backend=True)
        state = ledger.status(store, TARGET)
        offer = dict(needs_model=True, model="28轴", selection_digest=state["selection_digest"])
        remote = dict(
            model=None,
            corrected_sources=[SN],
            cycle=dict(cycle_id=TARGET + "#1"),
            identity=dict(robot_id="RP-1"),
            events=copies,
            decision_review=offer,
            basis_digest=state["basis_digest"],
        )
        history = dict(
            sn=SN, robot_id="RP-1", proof="f" * 64, events=old, tables=evidence.items(store, SN)
        )
        docs = [dict(sn_history=[history])]
        args = dict(
            inventory=[dict(manifest=dict(model="28轴"))],
            current=dict(model_unresolved=True, decision_review=deepcopy(offer)),
        )
        yield store, docs, remote, args


def test_pending_history_is_verification_only(setup_history):
    store, docs, remote, args = setup_history
    before = ledger.local_events(store, TARGET)
    for _ in range(2):
        assert serial.restore_history(store, TARGET, docs, remote, {}, "test", **args) == []
        assert store.canonical_sn(SN) == TARGET
        assert ledger.local_events(store, TARGET) == before
        assert len(ledger.local_events(store, SN)) == 1
        assert remote["model"] is None and remote["decision_review"]["needs_model"]


@pytest.mark.parametrize(
    "case", ["missing", "changed", "stale", "local", "manifest", "unlinked", "other"]
)
def test_no_unverified_restore(setup_history, case):
    store, docs, remote, args = setup_history
    if case == "missing":
        remote["decision_review"] = None
    elif case == "changed":
        args["current"]["decision_review"]["model"] = "24轴"
    elif case == "stale":
        remote["decision_review"]["selection_digest"] = "0" * 64
        args["current"]["decision_review"] = remote["decision_review"]
    elif case == "local":
        store.set_model_dof(TARGET, 24)
    elif case == "manifest":
        args["inventory"].append(dict(manifest=dict(model="24轴")))
    elif case == "unlinked":
        remote["events"] = []
    elif case == "other":
        remote["identity"]["robot_id"] = "RP-2"
    with pytest.raises(ValueError, match="机型|记录|原件"):
        serial.restore_history(store, TARGET, docs, remote, {}, "test", **args)
    assert store.canonical_sn(SN) == SN
    assert not ledger.local_events(store, SN)


def test_upload_continues_when_history_pending(lab, monkeypatch):
    api, service = lab
    with closing(service._records_store()) as store:
        store.set_model_dof(SN, 28)
        store.manual_preview = (SN, "RP-1", "ros2")
        store.save_light_observation(SN, True)
        ledger.ensure(store)
        ledger.record_local(store, SN)

    def pending(*args, **kwargs):
        assert api.events
        raise evidence.HistoryPending("历史记录需核对")

    with monkeypatch.context() as m:
        m.setattr(evidence, "automatic", pending)
        first = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
    assert first["transfer"]["uploaded"] > 0 and not first["unsent"]
    assert first["problems"] and not first["backup"]["complete"]
    assert api.backups[-1]["manifest"]["missing"] and api.blocks
    assert ledger.submission_issue(first, first["backup"])
    second = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
    assert second["transfer"]["uploaded"] == 0 and second["backup"]["complete"]
    assert second["basis_digest"] == first["basis_digest"] and not api.submissions


@pytest.mark.parametrize("key,kind", [("SYS-004", "ros2"), ("SYS-013/left", "socketcan")])
def test_copy_only_if_verified_and_identical_except_station(key, kind):
    def make(station, **fields):
        rec = entry(key, "temporary", "通过", kind=kind)
        rec["row"].update(station_id=station, **fields)
        rec["record_id"] = results._record_id(rec["observed_at"], rec["row"])
        return rec

    remote = make("02")
    assert results._same_station_copy(make(""), remote)
    for attr, val in (
        ("verdict", "不通过"),
        ("actual_result", "另一次实测"),
        ("tested_at", "2026-12-25T06:00:00Z"),
        ("robot_id", "RP-2"),
        ("operator", "其他人"),
        ("model_dof", 24),
    ):
        assert not results._same_station_copy(make("01", **{attr: val}), remote)
    remote["record_id"] = "a" * 64
    assert not results._same_station_copy(make("01"), remote)
