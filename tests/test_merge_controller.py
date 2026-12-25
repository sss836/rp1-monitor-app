"""Two independent PCs and a disposable robot. No network, motors or notifications."""

import base64
from contextlib import closing

import pytest
from fakes.fake_ledger import LedgerPlatform
from test_ledger_sync import CONTEXT, SN, Robot, entry
from test_motion_report_template import imported

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService


@pytest.fixture
def lab(tmp_path, monkeypatch):
    api = LedgerPlatform(unified=True)
    api.base_url = "https://factory.invalid"
    api.backups = []
    original = api.call

    def call(method, path, *, body=None, **kw):
        if method == "GET" and path.endswith("/backup"):
            return dict(items=api.backups[:])
        if "/files/" in path:
            _, sha, idx = path.rsplit("/", 2)
            f = next(
                f for item in api.backups for f in item["manifest"]["files"] if f["sha256"] == sha
            )
            return {"data": base64.b64encode(api.blocks[f["parts"][int(idx)]])}
        if body is not None:
            kw["payload"] = body
        reply = original(method, path, **kw)
        if "cycle" in reply:
            reply.update(measurement_contract=1, controller_check_contract=1)
        if method == "POST" and path.endswith("/backup"):
            if not any(x["fingerprint"] == reply["fingerprint"] for x in api.backups):
                api.backups.append(dict(manifest=kw["payload"], **reply))
        return reply

    svc = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "new")
    monkeypatch.setattr(api, "call", call)
    monkeypatch.setattr(svc, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(svc, "_require", lambda _: "tester")
    svc.client = api
    try:
        yield api, svc
    finally:
        svc.client = None
        svc.close()


@pytest.mark.parametrize("wiped", [True, False])
@pytest.mark.parametrize("replace_os", [True, False])
def test_controller_needs_same_machine_check_after_reconnect(
    lab, tmp_path, monkeypatch, wiped, replace_os
):
    api, svc = lab
    robot = Robot(tmp_path / "robot", monkeypatch)
    monkeypatch.setattr(sync, "station_ledger", robot.exchange)
    with closing(FactoryStore(tmp_path / "new")) as store:
        store.set_model_dof(SN, 28)
        sync.sync_robot(
            store,
            CONTEXT,
            SN,
            [entry("SYS-002", "a", "通过")],
            origin="desk",
            exchange=robot.exchange,
        )
        sync.sync_backend(store, api, SN)
        if wiped:
            robot.reimage(keep_collector=True)
        robot.machine.update(hw="hw-2", os="os-b" if replace_os else "os-a")
        paused = sync.robot_step(store, CONTEXT, SN, [], exchange=robot.exchange)
        assert paused["state"] == "identity_conflict"
    before = robot.exchange(CONTEXT, {"op": "read"})
    if wiped:
        assert not before["header"] and not before["event_ids"]
    payload = dict(sn=SN, live_controller=CONTEXT)
    calls = len(api.calls)
    check = svc._ledger("ledger_sync", payload)["identity_check"]
    assert check["old"] == "hw-1" and check["new"] == "hw-2" and check["os_changed"] == replace_os
    assert api.identity["hw_fingerprint"] == "hw-1"
    assert not any(method == "POST" for method, _ in api.calls[calls:])
    confirm = dict(
        token=check["token"], mode="fingerprint_changed", reason="铭牌一致，读取来源变化"
    )
    robot.machine["hw"] = "hw-3"
    with pytest.raises(NativePlatformError):
        svc._ledger("ledger_sync", dict(payload, controller_confirmation=confirm))
    robot.machine["hw"] = "hw-2"
    assert api.identity["hw_fingerprint"] == "hw-1"
    assert robot.exchange(CONTEXT, {"op": "read"})["header"] == before["header"]
    state = svc._ledger("ledger_sync", dict(payload, controller_confirmation=confirm))["ledger"]
    assert not state["problems"]
    assert api.identity["hw_fingerprint"] == "hw-2" and not api.submissions
    assert robot.exchange(CONTEXT, {"op": "read"})["header"]["hw_fingerprint"] == "hw-2"
    assert not svc._ledger("ledger_sync", payload)["ledger"]["problems"]
    with closing(FactoryStore(tmp_path / "new")) as store:
        result = sync.robot_step(store, CONTEXT, SN, [], exchange=robot.exchange)
        assert result["state"] == "synced"
        assert len(robot.exchange(CONTEXT, {"op": "read"})["event_ids"]) == 1


def test_mismatched_registration_cannot_enter_confirmation(lab, tmp_path, monkeypatch):
    api, svc = lab
    robot = Robot(tmp_path / "robot", monkeypatch)
    monkeypatch.setattr(sync, "station_ledger", robot.exchange)
    with closing(FactoryStore(tmp_path / "new")) as store:
        store.set_model_dof(SN, 28)
        sync.sync_robot(store, CONTEXT, SN, origin="A", exchange=robot.exchange)
        sync.sync_backend(store, api, SN)
    robot.machine.update(hw="other")
    api.identity["robot_id"] = "different"
    with pytest.raises(NativePlatformError):
        svc._ledger("ledger_sync", dict(sn=SN, live_controller=CONTEXT))
    assert not api.events and api.identity["hw_fingerprint"] == "hw-1"


@pytest.mark.parametrize(
    "history, local, edit, offset",
    [
        ("standing", "standing", False, 3600),
        ("walking", "walking", False, 3600),
        ("walking", "walking", True, 3600),
        ("running", "running", False, 3600),
        ("running", "walking", False, 3600),
        ("standing", "walking", False, 3600),
        ("walking", "walking", True, -3600),
        ("walking", "walking", True, 0),
    ],
)
def test_single_sync_merges_originals_without_promoting_old_motion(
    lab, tmp_path, history, local, edit, offset
):
    api, svc = lab
    sn = "SIM-REPORT"
    with closing(FactoryStore(tmp_path / "old")) as old:
        old.set_model_dof(sn, 28)
        sync.ensure(old)
        earlier = imported(old, tmp_path, history, source_kind="ros2", summary=True)
        sync.record_local(old, sn)
        state = sync.sync_backend(old, api, sn)
        assert evidence.sync(old, api, sn, state, "tester")["complete"]
    with closing(FactoryStore(tmp_path / "new")) as store:
        store.set_model_dof(sn, 28)
        recent = imported(
            store, tmp_path, local, source_kind="ros2", summary=True, start_offset=offset
        )
        if edit:
            row = next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-010/walking")
            store.save_report_edits(
                sn,
                [
                    dict(
                        row_key=row["row_key"],
                        source_token=row["source_token"],
                        fields=dict(verdict="通过", notes="本机已确认"),
                    )
                ],
            )
    result = svc._ledger("ledger_sync", dict(sn=sn))["ledger"]
    with closing(FactoryStore(tmp_path / "new")) as store:
        ids = {r["segment_id"] for r in store.list_segments(sn)}
        if offset == 0:
            assert ids == {recent["segment_id"]} and result["problems"]
            return
        assert not result["problems"] and result["backup"]["complete"]
        assert result["transfer"]["segments"] == 1
        assert ids == {recent["segment_id"], earlier["segment_id"]}
        counts = result["backup"]["counts"]
        assert counts["segment"] == counts["chart"] == 2
        if edit:
            row = next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-010/walking")
            assert bool(row["edited"]) == (offset > 0)
            if offset > 0:
                assert row["verdict"] == "通过" and row["notes"] == "本机已确认"
            assert store.db.execute("SELECT count(*) FROM report_edit_history").fetchone()[0] == 1
    count = len(api.events)
    again = svc._ledger("ledger_sync", dict(sn=sn))["ledger"]
    assert not again["problems"] and not again.get("recovered")
    assert len(api.events) == count and not api.submissions


@pytest.mark.parametrize("verdict", ["通过", "不通过"])
def test_scoped_walk_reconciles_cache_and_older_history(lab, tmp_path, verdict):
    from rp1_monitor import robot_result_sync as results
    from rp1_monitor.factory_bridge import RUNNING_NOT_APPLICABLE_NOTE
    from rp1_monitor.factory_result_summary import report_rows

    api, svc = lab
    sn, cid = "SIM-REPORT", "SIM-REPORT#1"
    parent, walking, running = "SYS-010", "SYS-010/walking", "SYS-010/running"
    with closing(FactoryStore(tmp_path / "old")) as old:
        old.set_model_dof(sn, 28)
        sync.ensure(old)
        earlier = imported(old, tmp_path, "walking", source_kind="ros2", summary=True)
        sync.record_local(old, sn)
        state = sync.sync_backend(old, api, sn)
        assert evidence.sync(old, api, sn, state, "tester")["complete"]
    with closing(FactoryStore(tmp_path / "new")) as store:
        store.set_model_dof(sn, 28)
        sync.ensure(store)
        walk = imported(
            store, tmp_path, "walking", source_kind="ros2", summary=True, start_offset=7200
        )
        pending = next(
            x for x in results._entries(store, sn, "SIM-PRINT") if x["row_key"] == parent
        )

        # An exact copy from the old station outranks the local summary on an ID tie.
        def copy_at(name):
            row = dict(pending["row"], station_id=name)
            return dict(pending, row=row, record_id=results._record_id(pending["observed_at"], row))

        copies = [copy_at(f"desk-{i}") for i in range(20)]
        cached = max(copies, key=lambda x: x["record_id"])
        station = min(copies, key=lambda x: x["record_id"])["row"]["station_id"]
        with store.db:
            results._remember(store, sn, {parent: cached})
        sync.record_entries(store, sn, [cached], origin="first", operator="")
        rows = {r["row_key"]: r for r in store.report_rows(sn)}
        store.save_report_edits(
            sn,
            [
                dict(
                    row_key=walking,
                    source_token=rows[walking]["source_token"],
                    fields=dict(verdict=verdict),
                ),
                dict(
                    row_key=running,
                    source_token=rows[running]["source_token"],
                    fields=dict(verdict="不适用"),
                ),
            ],
            station_id=station,
        )
        projected = next(
            x for x in report_rows(store, sn, include_robot_inputs=True) if x["row_key"] == parent
        )
        assert projected["robot_summary"] and projected["_verified_parent_source"]
        assert projected["_robot_candidate"]["row"]["verdict"] == verdict
        forged = dict(cached, record_id="f" * 64)
        with store.db:
            results._remember(store, sn, {parent: forged})
        assert not next(
            x for x in report_rows(store, sn, include_robot_inputs=True) if x["row_key"] == parent
        ).get("_verified_parent_source")
        with store.db:
            store.db.execute("DELETE FROM robot_result_cache WHERE row_key=?", (parent,))
            results._remember(store, sn, {parent: cached})
    result = svc._ledger("ledger_sync", dict(sn=sn))["ledger"]
    assert not result["problems"] and result["backup"]["complete"]
    assert result["transfer"]["segments"] == 1
    states = sync.core.project(api.events.values(), cid)
    assert states[parent]["verdict"] == states[walking]["verdict"] == verdict
    assert states[running]["verdict"] == "不适用"
    current = api.events[states[parent]["head"]]
    assert sync.core.actual_time(current) == sync.core.utc_time(walk["ended_at"])
    assert sync.core._row(current)["notes"] == RUNNING_NOT_APPLICABLE_NOTE
    count = len(api.events)
    again = svc._ledger("ledger_sync", dict(sn=sn))["ledger"]
    assert not again["problems"] and again["backup"]["complete"]
    assert len(api.events) == count and not api.submissions
    with closing(FactoryStore(tmp_path / "new")) as store:
        assert {s["segment_id"] for s in store.list_segments(sn)} == {
            earlier["segment_id"],
            walk["segment_id"],
        }
