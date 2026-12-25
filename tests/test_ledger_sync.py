"""Two desktops, one robot archive and a fake platform: union, reimage restore, final submission.

The robot side runs the real runtime code against a temporary home; the platform is an
in-memory stand-in that applies the same ledger rules. No hardware or network access.
"""

import shutil
from contextlib import closing

import pytest
from fakes.fake_ledger import LedgerPlatform as Platform

from rp1_monitor import collector_runtime as remote
from rp1_monitor import ledger_evidence, ledger_sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.robot_result_sync import synchronize

SN = "RP1-0001"
CONTEXT = {"robot_id": "RP-1"}


def install(home, sn=SN):
    root = home / remote.MANAGED
    name = "f" * 32
    (root / "releases" / name).mkdir(parents=True, exist_ok=True)
    remote._write(root / remote.MARKER, {"product": remote.PRODUCT, "schema": 1, "robot_id": "RP-1"})
    remote._write(root / "installation.json", {"release": name, "version": "1", "robot_id": "RP-1",
                                               "sample_sn": sn})
    return root


class Robot:
    def __init__(self, home, monkeypatch):
        self.home = home
        self.machine = {"os": "os-a", "hw": "hw-1"}
        monkeypatch.setattr(remote, "_fingerprints", lambda: (self.machine["os"], self.machine["hw"]))
        install(home)

    def exchange(self, context, body):
        return remote.main(dict(body, action="factory-ledger", robot_id=context["robot_id"]), _home=self.home)

    def reimage(self, *, keep_collector=False):
        shutil.rmtree(self.home / remote._LATEST_DIRECTORY)
        shutil.rmtree(self.home / remote.MANAGED, ignore_errors=True)
        self.machine["os"] = "os-b"
        if keep_collector:
            install(self.home)


def entry(row, record, verdict, at="2026-12-10T08:00:00+08:00", kind="human", operator="张三"):
    return {"row_key": row, "record_id": record, "observed_at": at,
            "row": {"row_key": row, "sample_id": SN, "robot_id": "RP-1", "source_kind": kind, "verdict": verdict,
                    "operator": operator, "actual_result": "记录", "model_dof": 28}}


def passing_board():
    group = [entry(key, "r-" + key, "通过", kind="ros2") for key in ledger_sync.core.BOARD_GROUP]
    for record in group:
        record["row"].update(board_batch="a" * 64, board_assessed_at="2026-12-10T08:00:00+08:00")
    return group


@pytest.fixture
def desks(tmp_path):
    with closing(FactoryStore(tmp_path / "a")) as a, closing(FactoryStore(tmp_path / "b")) as b:
        for store, station in ((a, "PC-01"), (b, "PC-02")):
            store.set_model_dof(SN, 28)
            with store.lock, store.db:
                store.db.execute("INSERT OR REPLACE INTO report_settings VALUES('station_id',?)", (station,))
            ledger_sync.ensure(store)
        yield a, b


def verdicts(store):
    return {row["row_key"]: row["original"] for row in ledger_sync.status(store, SN)["rows"]}


def test_stale_local_entry_never_replaces_a_newer_result_and_unseen_heads_conflict(desks):
    a, b = desks
    platform = Platform()
    new = entry("SYS-007", "new", "通过", "2026-12-10T13:40:00+08:00")
    stale = entry("SYS-007", "stale", "不通过")
    ledger_sync.record_entries(a, SN, [new], origin="A", operator="")
    assert not ledger_sync.record_entries(a, SN, [stale], origin="A", operator="")
    assert verdicts(a)["SYS-007"] == "通过"
    ledger_sync.sync_backend(a, platform, SN)
    ledger_sync.sync_backend(b, platform, SN, upload=False)
    # Even when only the remote hash is available, reading it at upload time is not consent.
    saved = ledger_sync.record_entries(b, SN, [stale], origin="B", operator="", seen_ids=set())
    assert not saved[0]["parents"]
    assert ledger_sync.sync_backend(b, platform, SN)["conflicts"][0]["row_key"] == "SYS-007"


def test_correction_missing_from_platform_blocks_report_even_after_review(desks):
    a, _ = desks
    platform = Platform()
    a.save_estop_pairing(SN, "fail")
    ledger_sync.record_entries(a, SN, [entry("SYS-012", "first", "不通过")], origin="A", operator="")
    before = ledger_sync.sync_backend(a, platform, SN)
    assert not ledger_sync.local_review_issue(a, before)
    row = next(r for r in a.report_rows(SN) if r["row_key"] == "SYS-012")
    a.save_report_edits(SN, [dict(row_key="SYS-012", source_token=row["source_token"],
                                  fields={"verdict": "通过"}, reason="模拟复核")])
    with pytest.raises(ledger_sync.LedgerSyncError, match="SYS-012 本机改判"):
        ledger_sync.final_submit(a, platform, SN, expected=ledger_sync.review_basis(before), acknowledged=[])
    assert not platform.submissions
    correction = entry("SYS-012", "second", "通过", "2026-12-10T13:40:00+08:00")
    ledger_sync.record_entries(a, SN, [correction], origin="A", operator="")
    assert not ledger_sync.local_review_issue(a, ledger_sync.sync_backend(a, platform, SN))


def test_any_desktop_reads_the_robot_and_retests_extend_history(tmp_path, monkeypatch, desks):
    a, b = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    first = ledger_sync.sync_robot(a, CONTEXT, SN, [entry("SYS-001", "a1", "通过"),
                                                     entry("SYS-002", "a2", "不通过", kind="ros2")],
                                   origin="PC-01", exchange=robot.exchange)
    assert first["state"] == "created" and first["pushed"] == 2
    # Desktop B has never seen this robot and still reads the earlier results from it.
    assert ledger_sync.sync_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)["pushed"] == 0
    assert verdicts(b)["SYS-002"] == "不通过"
    ledger_sync.sync_robot(b, CONTEXT, SN, [entry("SYS-002", "b1", "通过", "2026-12-10T09:00:00+08:00", "ros2")],
                           origin="PC-02", exchange=robot.exchange)
    ledger_sync.sync_robot(a, CONTEXT, SN, origin="PC-01", exchange=robot.exchange)
    assert verdicts(a)["SYS-002"] == verdicts(b)["SYS-002"] == "通过"
    assert len(ledger_sync.local_events(a, SN)) == len(ledger_sync.local_events(b, SN)) == 3
    status = ledger_sync.status(a, SN)
    assert status["basis_digest"] == ledger_sync.status(b, SN)["basis_digest"]
    assert all(row["display"] != "不通过" for row in status["rows"])


def test_schema_1_robot_entries_import_identically_on_every_desktop(tmp_path, monkeypatch, desks):
    a, b = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    old = entry("SYS-003", "old-1", "通过", "2026-12-09T08:00:00+08:00", "socketcan")
    remote.main({"action": "factory-latest", "robot_id": "RP-1", "sn": SN, "entries": [old]}, _home=robot.home)
    assert ledger_sync.sync_robot(a, CONTEXT, SN, origin="PC-01", exchange=robot.exchange)["imported"] == 1
    imported, = ledger_sync.local_events(a, SN)
    # Pure conversion: a desktop importing on its own derives the very same event.
    assert ledger_sync.from_v1(old, f"{SN}#1") == imported and imported["kind"] == "measurement"
    assert ledger_sync.sync_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)["imported"] == 0
    assert ledger_sync.local_events(b, SN) == [imported]
    assert ledger_sync.sync_robot(a, CONTEXT, SN, origin="PC-01", exchange=robot.exchange)["imported"] == 0


def test_reimaged_robot_is_restored_from_desktop_or_platform(tmp_path, monkeypatch, desks):
    a, b = desks
    robot, platform = Robot(tmp_path / "robot", monkeypatch), Platform()
    ledger_sync.sync_robot(a, CONTEXT, SN, [entry("SYS-001", "a1", "通过")], origin="PC-01", exchange=robot.exchange)
    archive = ledger_sync.robot_archive(a, SN)["archive_id"]
    ledger_sync.sync_backend(a, platform, SN)
    assert platform.identity["archive_id"] == archive and len(platform.events) == 1

    robot.reimage()
    lost = ledger_sync.sync_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)
    assert lost["state"] == "needs_identity" and lost["hw_fingerprint"] == "hw-1"
    # B pulls the platform copy; once the SN is confirmed the robot gets the full history back.
    ledger_sync.sync_backend(b, platform, SN)
    ledger_sync.bind_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)
    restored = ledger_sync.sync_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)
    assert restored["pushed"] == 1 and restored["archive_id"] != archive
    after = ledger_sync.sync_backend(b, platform, SN)
    assert platform.identity["archive_id"] == restored["archive_id"] and not after["problems"]
    assert platform.identity["os_instance_id"] == "os-b"

    robot.reimage(keep_collector=True)  # collector reinstalled with the SN: bind automatically
    again = ledger_sync.sync_robot(a, CONTEXT, SN, origin="PC-01", exchange=robot.exchange)
    assert again["state"] == "created" and again["pushed"] == 1


def test_final_submission_needs_acknowledged_pending_rows_and_never_reports_failed(tmp_path, monkeypatch, desks):
    a, b = desks
    robot, platform = Robot(tmp_path / "robot", monkeypatch), Platform()
    passed = passing_board() + [entry(code, "r-" + code, "通过") for code, _ in ledger_sync.PROJECT_ROWS
                                if code not in {"SYS-001", "SYS-011", "SYS-007", "SYS-008"}]
    ledger_sync.sync_robot(a, CONTEXT, SN, passed + [entry("SYS-007", "r7", "不通过")], origin="PC-01",
                           exchange=robot.exchange)
    status = ledger_sync.status(a, SN)
    assert [row["row_key"] for row in status["readiness"]["pending"]] == ["SYS-007", "SYS-008"]
    with pytest.raises(ledger_sync.LedgerSyncError) as error:
        ledger_sync.final_submit(a, platform, SN, acknowledged=["SYS-008"])
    assert error.value.code == "ledger_ack_mismatch" and not platform.submissions

    # Another desktop added a result the first one has not seen; submission syncs first.
    ledger_sync.sync_robot(b, CONTEXT, SN, [entry("SYS-008", "b8", "通过")], origin="PC-02", exchange=robot.exchange)
    ledger_sync.sync_backend(b, platform, SN)
    with pytest.raises(ledger_sync.LedgerSyncError):
        ledger_sync.final_submit(a, platform, SN, acknowledged=["SYS-007", "SYS-008"])
    platform.unified = True
    state = ledger_sync.sync_backend(a, platform, SN)
    backup = dict(complete=True, fingerprint="a" * 64,
                  tables_digest=ledger_evidence.digest(ledger_evidence.encode(ledger_evidence.items(a, SN))))
    receipt = ledger_sync.final_submit(a, platform, SN, acknowledged=["SYS-007"], note="执行者确认",
                                       tester="张三", uploader="李四", backup=backup,
                                       expected=ledger_sync.review_basis(state))
    displays = {row["row_key"]: row["display"] for row in receipt["report_rows"]}
    assert receipt["overall"] == "部分功能待测试" and displays["SYS-007"] == "需复测"
    assert displays["SYS-011"] == "通过（不适用）" and "不通过" not in displays.values()
    assert ledger_sync.current_cycle(a, SN)[1] == "SUBMITTED"
    # The next robot sync of any kind records the submission on the robot for other desktops.
    assert ledger_sync.robot_step(a, CONTEXT, SN, [], exchange=robot.exchange)["noted_submission"] == 1
    header = robot.exchange(CONTEXT, {"op": "read"})["header"]
    assert header["last_submission"]["overall"] == "部分功能待测试"
    assert "noted_submission" not in ledger_sync.robot_step(a, CONTEXT, SN, [], exchange=robot.exchange)


def test_concurrent_manual_decisions_block_until_decided_again(tmp_path, monkeypatch, desks):
    a, b = desks
    robot, platform = Robot(tmp_path / "robot", monkeypatch), Platform()
    ledger_sync.record_entries(a, SN, [entry("SYS-004", "a4", "通过", operator="张三")], origin="PC-01", operator="")
    ledger_sync.record_entries(b, SN, [entry("SYS-004", "b4", "不通过", operator="李四")], origin="PC-02", operator="")
    ledger_sync.sync_backend(a, platform, SN)
    ledger_sync.sync_backend(b, platform, SN)
    ledger_sync.sync_backend(a, platform, SN)
    status = ledger_sync.status(a, SN)
    assert status["readiness"]["hard_blockers"][0]["row_key"] == "SYS-004"
    with pytest.raises(ledger_sync.LedgerSyncError) as error:
        ledger_sync.final_submit(a, platform, SN, acknowledged=[])
    assert error.value.code == "ledger_conflict"
    # An older service supplied only the remote event hash, so first verify its actual time.
    assert ledger_sync.restore_summaries(a, platform, SN, status["cycle_id"]) == 1
    ledger_sync.record_entries(a, SN, [entry("SYS-004", "a4b", "通过", "2026-12-10T09:30:00+08:00")],
                               origin="PC-01", operator="")
    assert verdicts(a)["SYS-004"] == "通过"
    ledger_sync.sync_robot(a, CONTEXT, SN, origin="PC-01", exchange=robot.exchange)
    ledger_sync.sync_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)
    assert verdicts(b)["SYS-004"] == "通过" and not ledger_sync.status(b, SN)["readiness"]["hard_blockers"]


def test_reopened_cycle_only_takes_results_after_it_opened(tmp_path, monkeypatch, desks):
    a, b = desks
    robot, platform = Robot(tmp_path / "robot", monkeypatch), Platform()
    early = entry("SYS-001", "early", "不通过", "2026-12-10T08:00:00+08:00")
    ledger_sync.sync_robot(a, CONTEXT, SN, [early], origin="PC-01", exchange=robot.exchange)
    ledger_sync.sync_backend(a, platform, SN)
    platform.cycle = {"n": 2, "state": "OPEN", "opened_at": "2026-12-11T08:00:00+08:00"}
    ledger_sync.sync_backend(a, platform, SN)
    late = entry("SYS-001", "late", "通过", "2026-12-11T09:00:00+08:00")
    ledger_sync.sync_robot(a, CONTEXT, SN, [early, late], origin="PC-01", exchange=robot.exchange)
    assert [e["legacy_record_id"] for e in ledger_sync.local_events(a, SN, f"{SN}#2")] == ["late"]
    # B still believes cycle 1 and must learn the reopening from the platform first.
    behind = ledger_sync.sync_robot(b, CONTEXT, SN, origin="PC-02", exchange=robot.exchange)
    assert behind["state"] == "cycle_behind" and behind["robot_cycle"] == f"{SN}#2"


@pytest.mark.parametrize(("reply", "reason"), [
    ({"header": {"sn": "OTHER"}, "installed_sn": SN}, "identity_conflict"),
    ({"header": {"sn": SN}, "installed_sn": "OTHER"}, "identity_conflict"),
    ({"header": {"sn": SN, "hw_fingerprint": "a"}, "hw_fingerprint": "b"}, "identity_conflict"),
    ({"header": {"sn": SN}, "cycles": [SN + "#2"]}, "cycle_behind"),
    ({"header": None, "installed_sn": None}, "needs_identity"),
])
def test_robot_sync_does_not_write_legacy_results_when_archive_paused(desks, monkeypatch, reply, reason):
    a, _ = desks
    calls = []
    monkeypatch.setattr("rp1_monitor.robot_result_sync._entries",
                        lambda *args: [entry("SYS-003", "local", "通过", kind="ros2")])

    def latest(context, **request):
        calls.append(request)
        return {"sn": SN, "robot_id": "RP-1", "entries": []}

    def archive(context, request):
        assert request["op"] == "read"
        return reply

    result, _ = synchronize(a, CONTEXT, exchange=latest, ledger_exchange=archive)
    assert result["ledger"]["state"] == reason
    assert calls == [{}]
    binding = a.db.execute("SELECT synced_generation FROM robot_sample_binding WHERE sample_id=?", (SN,)).fetchone()
    if reason == "identity_conflict":
        assert binding is None  # Reject before even importing this robot's portable cache.
        assert not a.db.execute("SELECT 1 FROM robot_result_cache WHERE sn=?", (SN,)).fetchone()
        assert "诊断编号" in result["ledger"]["message"]
        assert not ledger_sync.local_events(a, SN)
    else:
        assert binding[0] is None


def test_robot_sync_keeps_schema_1_working_when_the_ledger_is_unavailable(tmp_path, monkeypatch, desks):
    a, _ = desks
    records = {}

    def exchange(context, *, sn=None, entries=()):
        for row in entries:
            records[row["row_key"]] = row
        return {"sn": SN, "robot_id": "RP-1", "entries": list(records.values())}

    def broken(context, body):
        raise ValueError("采集端版本过旧，不支持 factory-ledger")

    result, _ = synchronize(a, CONTEXT, exchange=exchange, ledger_exchange=broken)
    assert result["ledger"] == {"state": "error", "message": "采集端版本过旧，不支持 factory-ledger"}
    assert ledger_sync.last_status(a, SN)["robot"]["state"] == "error"
    robot = Robot(tmp_path / "robot", monkeypatch)
    result, _ = synchronize(a, CONTEXT, exchange=exchange, ledger_exchange=robot.exchange)
    assert result["ledger"]["state"] == "created" and len(ledger_sync.local_events(a, SN)) == 0
    with closing(FactoryStore(tmp_path / "a")) as reopened:  # opening installs record-change triggers
        names = [row[0] for row in reopened.db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")]
        assert names and not [name for name in names if "ledger" in name]


def test_native_service_syncs_and_submits_through_the_signed_in_session(tmp_path):
    from fakes.fake_ledger import add_ledger_routes
    from fakes.fake_mfg_backend import fake_mfg_backend, run_fake

    from rp1_monitor.platform_client import NativePlatformError
    from rp1_monitor.platform_workspace import NativePlatformService

    app, platform = fake_mfg_backend(), Platform(unified=True)
    add_ledger_routes(app, platform)
    service = NativePlatformService(tmp_path / "private")
    with run_fake(app) as url:
        try:
            service.operation("configure", {"url": url, "allow_http": True, "system": "MFG", "workstation_type": "MFG"})
            service.operation("login", app.state.account)
            with closing(service._records_store()) as store:
                store.set_model_dof(SN, 28)
                store.save_estop_pairing(SN, "pass")
                ledger_sync.record_entries(store, SN, passing_board() + [
                    entry(code, "r-" + code, "通过") for code, _ in ledger_sync.PROJECT_ROWS
                    if code not in {"SYS-001", "SYS-011", "SYS-007"}], origin="PC-01", operator="")
            synced = service.operation("ledger_sync", {"sn": SN})["ledger"]
            assert synced["unsent"] == 0 and len(platform.events) == 28
            assert [row["row_key"] for row in synced["readiness"]["pending"]] == ["SYS-007"]
            with pytest.raises(NativePlatformError) as error:
                service.operation("ledger_final_submit", {"sn": SN, "review_token": synced["review_token"], "acknowledged_rows": []})
            assert error.value.code == "ledger_ack_mismatch" and "重新确认" in error.value.message
            assert synced["backup"]["complete"], synced["backup"]
            final = dict(sn=SN, review_token=synced["review_token"], acknowledged_rows=["SYS-007"],
                         note="确认", tester_name="张三", report_uploader="李四")
            for change, code in [({"tester_name": ""}, "ledger_names_required"),
                                 ({"report_uploader": "zb"}, "ledger_names_required"),
                                 ({"review_token": None}, "ledger_basis_stale"),
                                 ({"archive_id": "old"}, "ledger_archive_mismatch")]:
                with pytest.raises(NativePlatformError) as error:
                    service.operation("ledger_final_submit", final | change)
                assert error.value.code == code and not platform.submissions
            done = service.operation("ledger_final_submit", final)
            assert done["receipt"]["archive_id"] and done["receipt"]["tester_name"] == "张三"
            assert done["receipt"]["report_uploader"] == "李四"
            assert done["receipt"]["backup_fingerprint"] == synced["backup"]["fingerprint"]
            assert done["receipt"]["overall"] == "部分功能待测试" and len(platform.submissions) == 1
            assert service.operation("ledger_status", {"sn": SN})["ledger"]["cycle_state"] == "SUBMITTED"
            assert service.operation("ledger_lookup", {"robot_id": "RP-1"}) == {"items": [], "session": service.session()}
        finally:
            service.close()


def test_sync_uploads_only_selected_sn_and_current_cycle(desks):
    a, _ = desks
    platform = Platform()
    for sn, n in [(SN, 1), (SN, 2), ("RP1-OTHER", 1)]:
        fact = ledger_sync.core.make_event(sn=sn, cycle_id=f"{sn}#{n}", row_key="SYS-001",
            kind="measurement", verdict="通过", hlc=[1000, 0, "PC-01"], origin="PC-01")
        ledger_sync.save_events(a, [fact], created_here=True)
    ledger_sync.sync_backend(a, platform, SN)
    assert [(e["sn"], e["cycle_id"]) for e in platform.events.values()] == [(SN, SN + "#1")]
    assert all(path.startswith(ledger_sync.BASE + SN) for _, path in platform.calls)
    assert len(ledger_sync.local_events(a, "RP1-OTHER", where=" AND on_backend=0")) == 1
    assert len(ledger_sync.local_events(a, SN, SN + "#2", where=" AND on_backend=0")) == 1


def test_review_basis_pins_even_a_change_to_another_nonpassing_verdict(desks):
    a, b = desks
    platform = Platform()
    ledger_sync.record_entries(a, SN, [entry("SYS-009", "one", "不通过", kind="ros2")], origin="A", operator="")
    shown = ledger_sync.sync_backend(a, platform, SN)
    ledger_sync.sync_backend(b, platform, SN)
    ledger_sync.record_entries(b, SN, [entry("SYS-009", "two", "中断", kind="ros2")], origin="B", operator="")
    ledger_sync.sync_backend(b, platform, SN)
    with pytest.raises(ledger_sync.LedgerSyncError) as caught:
        ledger_sync.final_submit(a, platform, SN, acknowledged=[r["row_key"] for r in shown["readiness"]["pending"]],
                                 expected=ledger_sync.review_basis(shown))
    assert caught.value.code == "ledger_basis_stale" and not platform.submissions


def test_concurrent_measurements_including_subitems_require_a_causal_retest(desks):
    a, b = desks
    platform = Platform()
    for desk, choice in ((a, "不通过"), (b, "通过")):
        ledger_sync.record_entries(desk, SN, [entry("SYS-009", choice, choice, kind="ros2"),
                                              entry("SYS-001/RP003", choice + "x", choice, kind="ros2")],
                                   origin=choice, operator="")
        ledger_sync.sync_backend(desk, platform, SN)
    state = ledger_sync.sync_backend(a, platform, SN)
    assert [r["row_key"] for r in state["conflicts"]] == ["SYS-009", "SYS-001/RP003"]
    assert state["subitem_verdicts"]["SYS-001/RP003"] == "冲突"
    assert {r["verdict"] for r in state["conflicts"][0]["heads"]} == {"不通过", "通过"}
    assert {r["row_key"]: r for r in state["rows"]}["SYS-009"]["display"] == "待裁决"
    with pytest.raises(ledger_sync.LedgerSyncError, match="冲突"):
        ledger_sync.final_submit(a, platform, SN, acknowledged=[])
    assert ledger_sync.restore_summaries(a, platform, SN, state["cycle_id"]) == 2
    ledger_sync.record_entries(a, SN, [entry("SYS-009", "replay", "通过", kind="ros2")], origin="A", operator="")
    assert ledger_sync.status(a, SN)["conflicts"][0]["row_key"] == "SYS-009"
    ledger_sync.record_entries(a, SN, [entry("SYS-009", "resolve", "通过", at="2026-12-10T08:00:00.000001+08:00", kind="ros2"),
                                       entry("SYS-001/RP003", "resolve-x", "通过")], origin="A", operator="")
    resolved = ledger_sync.sync_backend(a, platform, SN)
    assert not resolved["conflicts"]
    assert resolved["subitem_verdicts"]["SYS-001/RP003"] == "通过"


def test_incomplete_ack_does_not_mark_sent_and_recovery_locks_domain(desks, monkeypatch):
    a, _ = desks
    platform = Platform()
    original = platform.call
    ledger_sync.record_entries(a, SN, [entry("SYS-001", "one", "通过")], origin="A", operator="")

    def empty_post(method, path, **kwargs):
        response = original(method, path, **kwargs)
        return {} if method == "POST" else response

    monkeypatch.setattr(platform, "call", empty_post)
    with pytest.raises(ledger_sync.LedgerSyncError, match="回执"):
        ledger_sync.sync_backend(a, platform, SN, owner="demo")
    assert ledger_sync.status(a, SN)["unsent"] == 1
    assert not a.sn_domain(SN)["locked"]
    assert ledger_sync.sync_backend(a, platform, SN, owner="demo")["unsent"] == 0
    assert len(platform.events) == 1 and a.sn_domain(SN)["locked"]
    with pytest.raises(ValueError, match="锁定"):
        a.set_sn_domain(SN, "RD", "demo")


def test_reconcile_restored_platform_and_avoid_transferring_to_another_site(desks):
    a, _ = desks
    platform = Platform()
    platform.base_url = "https://site.invalid"
    ledger_sync.record_entries(a, SN, [entry("SYS-001", "one", "通过")], origin="A", operator="")
    ledger_sync.sync_backend(a, platform, SN, owner="demo")
    assert a.sn_domain(SN)["locked"] == 1
    platform.events.clear()
    assert ledger_sync.sync_backend(a, platform, SN)["unsent"] == 0
    assert len(platform.events) == 1
    platform.base_url = "https://other.invalid"
    with pytest.raises(ledger_sync.LedgerSyncError, match="另一平台"):
        ledger_sync.sync_backend(a, platform, SN)


def test_only_bound_robot_can_push_events(tmp_path, monkeypatch, desks):
    a, _ = desks
    robot, platform = Robot(tmp_path / "robot", monkeypatch), Platform()
    ledger_sync.sync_robot(a, CONTEXT, SN, [entry("SYS-001", "one", "通过")], origin="A", exchange=robot.exchange)
    platform.identity = {"robot_id": "different", "archive_id": "conflict"}
    with pytest.raises(ledger_sync.LedgerSyncError, match="身份"):
        ledger_sync.sync_backend(a, platform, SN)
    assert not platform.events and not any(method == "POST" for method, _ in platform.calls)


def test_conflict_fetch_is_selective_read_only_and_keeps_both_heads(desks):
    a, b = desks
    platform = Platform()
    pending = entry("SYS-004", "pending", "待复核", kind="ros2")
    pending["row"]["notes"] = "核对参数" * 1100
    pending["row"]["actual_result"] = "电机参数" * 2800 + "末台 PnE7A=93"
    ledger_sync.record_entries(a, SN, [pending, entry("SYS-002", "other", "通过")], origin="A", operator="")
    ledger_sync.sync_backend(a, platform, SN)
    ledger_sync.record_entries(b, SN, [entry("SYS-004", "pass", "通过", kind="ros2")], origin="B", operator="")
    state = ledger_sync.sync_backend(b, platform, SN)
    assert state["missing_summaries"] == 2
    platform.calls.clear()
    assert ledger_sync.restore_conflict_summaries(b, platform, state) == state
    assert not platform.calls
    state["review_contract"] = 1
    restored = ledger_sync.restore_conflict_summaries(b, platform, state)
    assert restored["missing_summaries"] == 1
    assert ledger_sync.review_basis(restored) == ledger_sync.review_basis(state)
    assert restored["readiness"]["hard_blockers"] == state["readiness"]["hard_blockers"]
    heads = restored["conflicts"][0]["heads"]
    assert {head["verdict"] for head in heads} == {"待复核", "通过"}
    assert {head["notes"] for head in heads} == {pending["row"]["notes"], ""}
    assert {head["actual_result"] for head in heads} == {pending["row"]["actual_result"], "记录"}
    assert all(head["observed_at"] == pending["observed_at"] and not head["needs_summary"] for head in heads)
    assert ledger_sync.restore_conflict_summaries(b, platform, restored) == restored
    assert len(platform.calls) == 1 and platform.calls[0][0] == "GET"
    assert platform.calls[0][1].count("summary_ids=") == 1


@pytest.mark.parametrize("reason", ["timeout", "unsupported"])
def test_native_sync_keeps_conflicts_visible_after_summary_failure_and_retry(tmp_path, desks, monkeypatch, reason):
    from rp1_monitor.platform_client import NativePlatformError
    from rp1_monitor.platform_workspace import NativePlatformService

    a, b = desks
    platform = Platform()
    platform.base_url = "https://factory.invalid"
    for store, choice in ((a, "待复核"), (b, "通过")):
        ledger_sync.record_entries(store, SN, [entry("SYS-004", choice, choice, kind="ros2")],
                                   origin=choice, operator="")
    ledger_sync.sync_backend(a, platform, SN)
    original = platform.call
    downloads = []

    def intermittent(method, path, **kwargs):
        if "summary_ids=" in path:
            downloads.append(path)
            if len(downloads) == 1:
                if reason == "unsupported":
                    return {"events": []}
                raise NativePlatformError("request_deadline_exceeded")
        return original(method, path, **kwargs) | {"review_contract": 1}

    service = NativePlatformService(tmp_path / "private", factory_directory=b.directory)
    monkeypatch.setattr(platform, "call", intermittent)
    monkeypatch.setattr(service, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(service, "_require", lambda permission: "user")
    service.client = platform
    try:
        first = service._ledger("ledger_sync", {"sn": SN})["ledger"]
        assert first["unsent"] == 0 and first["missing_summaries"] == 1
        assert "诊断编号" in first["summary_issue"]
        second = service._ledger("ledger_sync", {"sn": SN})["ledger"]
        assert second["missing_summaries"] == 0 and "summary_issue" not in second
        assert first["basis_digest"] == second["basis_digest"]
        assert len(downloads) == 2 and len(second["conflicts"]) == 1
        with pytest.raises(NativePlatformError, match="ledger_conflict"):
            service._ledger("ledger_final_submit", {"sn": SN, "review_token": second["review_token"]})
        assert len(platform.events) == 2 and not platform.submissions
    finally:
        service.client = None
        service.close()


def test_restore_summaries_and_fresh_model_on_replacement_station(tmp_path, desks, monkeypatch):
    a, _ = desks
    platform = Platform()
    ledger_sync.record_entries(a, SN, [entry("SYS-001", "one", "通过")], origin="A", operator="")
    ledger_sync.sync_backend(a, platform, SN)
    old = platform.call
    monkeypatch.setattr(platform, "call", lambda *args, **kw: {**old(*args, **kw), "model": "28轴"})
    with closing(FactoryStore(tmp_path / "replacement")) as b:
        state = ledger_sync.sync_backend(b, platform, SN)
        assert state["model"] == "28轴" and b.model_dof(SN) == 28
        assert state["missing_summaries"] == 1
        assert ledger_sync.restore_summaries(b, platform, SN, state["cycle_id"]) == 1
        assert ledger_sync.status(b, SN)["rows"][0]["actual_result"] == "记录"
        assert ledger_sync.restore_summaries(b, platform, SN, state["cycle_id"]) == 0
        assert state["basis_digest"] == ledger_sync.status(b, SN)["basis_digest"]


def test_robot_receipt_never_moves_back_and_cycle_change_drops_old_pointer(tmp_path, monkeypatch, desks):
    a, _ = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    initial = ledger_sync.sync_robot(a, CONTEXT, SN, origin="A", exchange=robot.exchange)
    cycle_id = initial["cycle_id"]
    receipt = {"cycle_id": cycle_id, "revision": 1, "report_id": "report-1", "overall": "通过"}
    ledger_sync.remember_cycle(a, SN, cycle_id, "SUBMITTED", receipt=receipt)
    ledger_sync.note_submission(CONTEXT, {**receipt, "report_id": "report-2", "revision": 2}, exchange=robot.exchange)
    assert "noted_submission" not in ledger_sync.robot_step(a, CONTEXT, SN, [], exchange=robot.exchange)
    for note in (receipt, {**receipt, "revision": 2}, {**receipt, "cycle_id": "OTHER#3"}):
        with pytest.raises(ValueError):
            robot.exchange(CONTEXT, {"op": "note_submission", "expected_archive_id": initial["archive_id"],
                                     "submission": note})
    assert robot.exchange(CONTEXT, {"op": "read"})["header"]["last_submission"]["report_id"] == "report-2"
    ledger_sync.remember_cycle(a, SN, f"{SN}#2", "OPEN")
    assert ledger_sync.last_receipt(a, SN) is None


def test_identity_conflict_remains_read_only_across_disconnects(desks):
    a, _ = desks
    platform = Platform()
    ledger_sync.record_entries(a, SN, [entry("SYS-001", "one", "通过")], origin="A", operator="")

    def wrong_machine(context, body):
        return {"header": {"sn": "another"}}

    def disconnect(context, body):
        raise TimeoutError()

    for exchange in (wrong_machine, disconnect):
        assert ledger_sync.robot_step(a, CONTEXT, SN, [], exchange=exchange)["state"] == "identity_conflict"
        preview = ledger_sync.sync_backend(a, platform, SN)
        assert preview["problems"] and preview["unsent"] == 1
        with pytest.raises(ledger_sync.LedgerSyncError, match="铭牌"):
            ledger_sync.final_submit(a, platform, SN, acknowledged=[])
        assert all(method == "GET" for method, _ in platform.calls)


@pytest.mark.parametrize("field", ["event_count", "basis_digest", "sn"])
def test_malformed_inventory_never_marks_local_events_as_sent(desks, monkeypatch, field):
    a, _ = desks
    platform = Platform()
    ledger_sync.record_entries(a, SN, [entry("SYS-001", "one", "通过")], origin="A", operator="")
    original = platform.call

    def omit(method, path, **kwargs):
        result = original(method, path, **kwargs)
        if method == "GET" and platform.events:
            result.pop(field)
        return result

    monkeypatch.setattr(platform, "call", omit)
    with pytest.raises(ledger_sync.LedgerSyncError, match="回执"):
        ledger_sync.sync_backend(a, platform, SN)
    assert ledger_sync.status(a, SN)["unsent"] == 1
    assert len(platform.events) == 1


def wireless(code="SYS-014", status="已测量"):
    from rp1_monitor.wifi_device import image_key

    release = dict(BOARD="robopi2", VERSION="2.0.5", REVISION="2.0.5", BUILD_REPOSITORY_COMMIT="synthetic")
    env = dict(image=dict(release, IMAGE_UUID="a40af328-7978-4f20-8b50-9003cedbc123"), runtime=release)
    return dict(code=code, status=status, sn=SN, robot_id="RP-1", source_kind="ros2", environment=env,
                image=image_key(env), report_id=None, stream_id="synthetic", restored=True,
                sta=dict(ssid="PRIVATE_SSID", ipv4="PRIVATE_ADDR", signal_pct=72), dhcp_ms=81.5,
                gateway=dict(sent=5, received=4, avg_ms=2, max_ms=4),
                error="PRIVATE_ERROR" if status == "未完成" else "")


def sync_desk(store, robot, exchange=None):
    def latest(context, **request):
        return remote.main(dict(request, action="factory-latest", robot_id=context["robot_id"]), _home=robot.home)

    return synchronize(store, CONTEXT, exchange=latest, ledger_exchange=exchange or robot.exchange)[0]


@pytest.mark.parametrize("dof", [24, 28])
def test_motor_details_round_trip_through_robot_ledger_and_export(tmp_path, monkeypatch, desks, dof):
    import csv
    import io
    import json
    from uuid import uuid4

    from test_motor_profile import MockMotor

    from rp1_monitor import motor_parameters_remote as params
    from rp1_monitor.factory_result_summary import build_result_csv
    from rp1_monitor.robot_result_sync import _entries

    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    for desk in desks:
        desk.set_model_dof(SN, dof)
    sync_desk(first, robot)
    monkeypatch.setattr(params, "guard_processes", lambda: None)
    profile = params.default_profile()
    targets = [dict(address=f"can{i // 7}/{i % 7 + 1}", model=1, motor_id=i % 7 + 1, interface=f"can{i // 7}")
               for i in range(dof)]
    bus = MockMotor(params.model_defaults(1))
    result = params.read_all(targets, "a" * 64, "b" * 64, bus, extended=True, profile=profile)
    assert not bus.writes
    identity = dict(robot_id=CONTEXT["robot_id"], dof=dof, request_id=str(uuid4()))
    request = dict(identity, operation="check", selected=[], expected_digest="", profile=profile)
    result.update(identity, state="checked", observed_at="2026-12-20T12:00:00Z")
    receipt = tmp_path / f"{identity['request_id']}-{uuid4()}.json"
    receipt.write_text(json.dumps(dict(sn=SN, request=request, result=result)))
    first.add_attachment(SN, 1, receipt)
    expected = {r["row_key"]: r for r in first.report_rows(SN)}
    actual = expected["SYS-004"]["actual_result"]
    assert len(actual) > 8000 and actual.count("CAN_TIMEOUT ") == dof
    assert actual.count("扩展项实测") == actual.count("PnE7A=") == dof
    assert len(expected["SYS-004"]["criterion_source"]) > 256

    # Seed the old schema-1 view and both caches with a cut copy that sorts *after* the full ID.
    full = next(e for e in _entries(first, SN, "RP-1") if e["row_key"] == "SYS-004")
    legacy = dict(full, record_id="f" * 64, row=dict(full["row"],
                  actual_result=actual[:3990] + "…（摘要已截短）",
                  criterion_source=expected["SYS-004"]["criterion_source"][:246] + "…（摘要已截短）"))
    remote.main(dict(action="factory-latest", robot_id="RP-1", sn=SN, entries=[legacy]), _home=robot.home)
    sync_desk(second, robot)
    assert next(r for r in second.report_rows(SN) if r["row_key"] == "SYS-004")["actual_result"].endswith("摘要已截短）")
    with pytest.raises(ValueError, match="SYS-004 旧摘要已截短"):
        second.export_test_report(SN, tmp_path / "reports")
    assert "旧摘要已截短" in ledger_sync.local_review_issue(second, ledger_sync.status(second, SN))
    sync_desk(first, robot)
    # An old workstation retry must not downgrade the full row.
    latest = remote.main(dict(action="factory-latest", robot_id="RP-1", sn=SN, entries=[legacy]), _home=robot.home)
    assert next(e for e in latest["entries"] if e["row_key"] == "SYS-004") == full
    sync_desk(second, robot)
    imported = {r["row_key"]: r for r in second.report_rows(SN)}
    csv_rows = list(csv.reader(io.StringIO(build_result_csv(second, SN).decode("utf-8-sig"))))
    for key in ("SYS-003", "SYS-004"):
        for field in ("actual_result", "criterion", "criterion_source", "notes", "verdict"):
            assert imported[key][field] == expected[key][field]
        assert expected[key]["actual_result"] in next(r for r in csv_rows if key in r)
    from pathlib import Path

    html = Path(second.export_test_report(SN, tmp_path / "reports")).read_text()
    assert html.count("扩展项实测") == dof and f"{targets[-1]['address']} 扩展项实测" in html
    assert "摘要已截短" not in html
    ledger = ledger_sync.status(second, SN)
    assert not ledger_sync.local_review_issue(second, ledger)
    assert next(r for r in ledger["rows"] if r["row_key"] == "SYS-004")["actual_result"] == actual
    platform = Platform()
    ledger_sync.sync_backend(second, platform, SN)
    assert any((e.get("summary") or {}).get("entry") == full for e in platform.events.values())
    assert any((e.get("summary") or {}).get("entry") == legacy for e in platform.events.values())
    before = len(ledger_sync.local_events(first, SN))
    sync_desk(first, robot)
    assert len(ledger_sync.local_events(first, SN)) == before


def test_truncated_motor_head_blocks_submit_even_across_workstations(desks):
    from rp1_monitor.factory_result_summary import motor_detail_issue

    a, b = desks
    platform = Platform(unified=True)
    limits = "；".join(f"{k} 实际 -12.5 ～ 12.5，期望 -12.5 ～ 12.5" for k in ("KP", "KD", "POS", "SPD", "TOR"))
    lines = [f"can{i // 7}/{i % 7 + 1}：型号 1。 回执量程：{limits}。 CAN_TIMEOUT 0 ms" for i in range(24)]
    header = "回执记录覆盖 24/24 台；检查已返回。\n"
    partial = header + "\n".join(lines[:15])
    truncated = partial.rsplit("CAN_TIMEOUT", 1)[0] + "CAN_…（摘要已截短）"
    complete = header + "\n".join(lines)
    assert not motor_detail_issue("SYS-004", complete, "通过")
    assert "明细不完整" in motor_detail_issue("SYS-004", partial, "通过")
    assert "明细不完整" in motor_detail_issue("SYS-004", complete.replace("can0/1", "can0/2"), "通过")
    old = entry("SYS-004", "old", "通过", kind="ros2")
    old["row"]["actual_result"] = truncated
    ledger_sync.record_entries(a, SN, [old], origin="PC-01", operator="")
    ledger_sync.sync_backend(a, platform, SN)
    state = ledger_sync.sync_backend(b, platform, SN)
    assert "尚未取回" in ledger_sync.local_review_issue(b, state)
    state = ledger_sync.restore_conflict_summaries(b, platform, state)
    issue = ledger_sync.local_review_issue(b, state)
    assert "量程 15/24 台" in issue and "CAN_TIMEOUT 14/24 台" in issue
    with pytest.raises(ledger_sync.LedgerSyncError, match="旧摘要已截短"):
        ledger_sync.final_submit(b, platform, SN, expected=ledger_sync.review_basis(state), acknowledged=[])
    assert not platform.submissions
    newer = entry("SYS-004", "new", "不通过", "2026-12-11T09:00:00+08:00", kind="ros2")
    newer["row"]["actual_result"] = complete
    ledger_sync.record_entries(a, SN, [newer], origin="PC-01", operator="")
    state = ledger_sync.sync_backend(a, platform, SN)
    assert not ledger_sync.local_review_issue(a, state)
    assert next(r["original"] for r in state["rows"] if r["row_key"] == "SYS-004") == "不通过"


@pytest.mark.parametrize("retested", [False, True])
def test_motor_backfill_cannot_revive_a_pass_before_a_failed_retest(desks, retested):
    from rp1_monitor.robot_result_sync import legacy_motor_id

    first, second = desks
    full = entry("SYS-004", "new", "通过", kind="ros2")
    full["row"]["actual_result"] = "逐台参数" * 2800
    old = dict(full, record_id=legacy_motor_id(full), row=remote.legacy_summary_fields(full["row"]))
    assert old["record_id"] and old["row"]["actual_result"].endswith("摘要已截短）")
    original, = ledger_sync.record_entries(first, SN, [old], origin="PC-01", operator="")
    other, = ledger_sync.record_entries(first if retested else second, SN, [
        entry("SYS-004", "other", "不通过", "2026-12-10T09:00:00+08:00", kind="ros2")
    ], origin="PC-02", operator="")
    if not retested:
        ledger_sync.save_events(first, [other])
    created = ledger_sync.record_entries(first, SN, [full], origin="PC-01", operator="")
    assert not created
    assert verdicts(first)["SYS-004"] == "不通过"
    assert not ledger_sync.status(first, SN)["conflicts"]
    assert {e["event_id"] for e in ledger_sync.local_events(first, SN)} == {original["event_id"], other["event_id"]}


def test_long_motor_record_survives_legacy_limits_and_byte_budget_is_checked(tmp_path, monkeypatch, desks):
    from rp1_monitor.factory_bridge import read_result_csv
    from rp1_monitor.robot_result_sync import is_pending

    first, second = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    sync_desk(first, robot)
    current = next(r for r in first.report_rows(SN) if r["row_key"] == "SYS-003")
    detail = "固件结果" * 50000 + "最后一台"
    first.save_report_edits(SN, [dict(row_key="SYS-003", source_token=current["source_token"],
                                      fields={"actual_result": detail, "verdict": "待复核"})])
    sync_desk(first, robot)
    sync_desk(second, robot)
    assert next(r for r in second.report_rows(SN) if r["row_key"] == "SYS-003")["actual_result"] == detail
    assert next(r for r in ledger_sync.status(second, SN)["rows"] if r["row_key"] == "SYS-003")["actual_result"] == detail
    _, _, rows = read_result_csv(second.export_result_summary(SN, tmp_path / "export"))
    assert next(row for row in rows if row[7] == "SYS-003")[13] == detail
    previous = ledger_sync.local_events(first, SN)
    detail = "固件结果" * 180000 + "最后一台"
    first.save_report_edits(SN, [dict(row_key="SYS-003", source_token=current["source_token"],
                                      fields={"actual_result": detail})])
    with pytest.raises(ValueError, match="SYS-003.*2 MiB.*未同步"):
        sync_desk(first, robot)
    assert is_pending(first, SN)
    assert next(r for r in first.report_rows(SN) if r["row_key"] == "SYS-003")["actual_result"] == detail
    assert ledger_sync.local_events(first, SN) == previous


def test_wireless_history_round_trip_and_reimage(tmp_path, monkeypatch, desks):
    from rp1_monitor.robot_result_sync import is_pending

    a, b = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    for code, status in (("SYS-014", "有丢包"), ("SYS-015", "已中断"), ("SYS-014", "已测量")):
        a.save_wifi(wireless(code, status))
    originals = a.wifi_history(SN)
    assert is_pending(a, SN)
    sync_desk(a, robot)
    assert not is_pending(a, SN)
    sync_desk(b, robot)
    history = b.wifi_history(SN)
    assert [(r["code"], r["saved"], r["status"]) for r in history] == [
        (r["code"], r["saved"], r["status"]) for r in originals]
    assert history[0]["gateway"]["received"] == 4 and history[0]["dhcp_ms"] == 81.5
    assert all(r["robot_summary"] for r in history) and not b.wifi_history("OTHER")
    assert not b.db.execute("SELECT 1 FROM wifi_tests").fetchone()
    assert not ledger_sync.local_events(b, SN)
    assert not any(r["case_code"] in ("SYS-014", "SYS-015") for r in b.report_rows(SN))
    for path in (robot.home / remote._LATEST_DIRECTORY).glob("*.json"):
        assert b"PRIVATE_" not in path.read_bytes()
    b.save_wifi(wireless("SYS-015", "未完成"))
    sync_desk(b, robot)
    sync_desk(a, robot)
    sync_desk(a, robot)
    assert [r["status"] for r in a.wifi_history(SN)] == ["未完成", "已测量", "已中断", "有丢包"]
    assert a.wifi_history(SN)[1]["sta"]["ssid"] == "PRIVATE_SSID"
    robot.reimage(keep_collector=True)
    sync_desk(b, robot)
    with closing(FactoryStore(tmp_path / "c")) as c:
        sync_desk(c, robot)
        assert len(c.wifi_history(SN)) == 4


@pytest.mark.parametrize("failure", ["old", "wrong_sn", "wrong_robot", "broken", "missing", "lost_receipt"])
def test_wireless_retains_unconfirmed_rows_until_retry(tmp_path, monkeypatch, desks, failure):
    from rp1_monitor.robot_result_sync import is_pending

    a, b = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    a.save_wifi(wireless())
    a.save_estop_pairing(SN, "pass")

    def unreliable(context, body):
        value = robot.exchange(context, body)
        if failure == "old":
            value.pop("has_wireless", None)
        if body["op"] == "wireless":
            if failure == "wrong_sn":
                value["sn"] = "OTHER"
            if failure == "wrong_robot":
                value["robot_id"] = "OTHER"
            if failure == "broken":
                value["events"][0]["gateway"]["received"] = 0
            if failure == "missing":
                value["events"] = []
            if failure == "lost_receipt":
                raise TimeoutError
        return value

    result = sync_desk(a, robot, unreliable)
    assert "诊断编号" in result["ledger"]["wireless_issue"]
    assert is_pending(a, SN) and not a.wifi_history(SN)[0].get("on_robot")
    assert "SYS-012" in {e["row_key"] for e in result["entries"]}
    assert sync_desk(a, robot)["ledger"]["wireless_count"] == 1
    assert not is_pending(a, SN)
    sync_desk(b, robot)
    assert len(b.wifi_history(SN)) == 1


def test_wireless_archive_refuses_foreign_or_private_fields(tmp_path, monkeypatch, desks):
    from rp1_monitor import wifi_archive

    a, _ = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    a.save_wifi(wireless())
    state = sync_desk(a, robot)["ledger"]
    request = dict(op="wireless", sn=SN, expected_archive_id=state["archive_id"])
    saved = robot.exchange(CONTEXT, request)["events"]
    for invalid in (dict(source_kind="simulated"), dict(robot_id="other"), dict(sn="OTHER"),
                    dict(code="SYS-001"), dict(ssid="secret"), dict(up=dict(secret=1)), dict(dhcp_ms=42)):
        changed = dict(saved[0], **invalid)
        changed["sha256"] = wifi_archive.digest(changed)
        with pytest.raises(ValueError):
            robot.exchange(CONTEXT, dict(request, events=[changed]))
    assert robot.exchange(CONTEXT, request)["events"] == saved
    with pytest.raises(ValueError):
        robot.exchange(CONTEXT, dict(request, expected_archive_id="changed"))
    install(robot.home, "OTHER")
    with pytest.raises(ValueError):
        robot.exchange(CONTEXT, request)


def test_wireless_cross_station_through_packaged_helper_and_native_window(tmp_path, monkeypatch, desks):
    import time
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from PySide6.QtWidgets import QApplication
    from test_robot_factory_latest import RobotChannel

    from rp1_monitor import desktop_robot_results
    from rp1_monitor.deploy_policy import station_headers
    from rp1_monitor.desktop_factory import FactoryPanel
    from rp1_monitor.factory_client import FactoryClient
    from rp1_monitor.station import StationConnection, create_station_app

    a, _ = desks
    home = tmp_path / "remote"
    install(home)
    identity = dict(robot_id="RP-1", source_kind="ros2")
    monkeypatch.setattr(FactoryClient, "probe", lambda client: dict(identity))
    relay = "http://127.0.0.1:12345"
    env = wireless()["environment"]

    def desktop(name):
        directory = tmp_path / name
        app = create_station_app(directory)
        transport = SimpleNamespace(is_active=lambda: True, open_session=lambda timeout: RobotChannel(home))
        tunnel = SimpleNamespace(url=relay, transport=transport)
        app.state.station.connections["RP-1"] = StationConnection(
            tunnel, dict(identity), "tech@mock-robot", ("mock-robot", 22, 8891), relay_url=relay)
        context = dict(CONTEXT, relay_url=relay, station_url="http://127.0.0.1:18980",
                       station_token_file=directory / "viewer-token.txt", connected=True)
        client = TestClient(app, base_url=context["station_url"])
        headers = station_headers(context)

        def post(path, body):
            response = client.post("/api/v1/station/" + path, headers=headers,
                                   json=dict(body, robot_id="RP-1", relay_url=relay))
            assert response.status_code == 200, response.text
            return response.json()

        def sync(store, ctx):
            return synchronize(store, ctx, exchange=lambda _, **data: post("factory-latest", data),
                               ledger_exchange=lambda _, data: post("factory-ledger", data))

        return context, sync

    first, upload = desktop("station-1")
    a.save_wifi(dict(wireless(), gateway=dict(sent=5, received=5)))
    a.save_wifi(dict(wireless("SYS-015", "有丢包"), idle=dict(sent=100, received=95),
                     up=dict(sent=25, received=24), down=dict(sent=25, received=24),
                     recovery=dict(sent=100, received=100)))
    result, _ = upload(a, first)
    assert result["ledger"]["wireless_count"] == 2
    second, download = desktop("station-2")
    monkeypatch.setattr(desktop_robot_results, "synchronize", download)
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: relay, tmp_path / "new-factory", lambda: second)
    try:
        panel.set_frame(dict(identity, stream_id="new-stream"))
        panel.robot_results.poll()
        deadline = time.monotonic() + 8
        while panel.robot_results.worker and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert panel.sn == SN and panel.robot_results.worker is None
        assert set(panel.robot_results.entries) == {"SYS-014", "SYS-015"}
        assert panel.workbench.case_items["SYS-015"].text(1) == "有历史"
        panel._wifi_timer.stop()
        panel.bind_image(panel.image_session(), dict(identity, report_id="new-rp002", result="needs_review",
                         details=dict(snapshot=env["image"]), factory_observations=dict(environment=env)))
        for code in ("SYS-014", "SYS-015"):
            assert panel.workbench.case_items[code].text(1) == "通过 · 机器人"
            assert "机器人档案" in panel.workbench.evidence_labels[code].text()
        assert "95.0%" in panel.workbench.evidence_labels["SYS-015"].text()
        assert not panel.store.db.execute("SELECT 1 FROM board_evidence").fetchone()
    finally:
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("contract", [None, True, 1, 2])
def test_unified_wireless_other_station_preserves_measurement_identity(tmp_path, desks, monkeypatch, contract):
    from rp1_monitor import wifi_archive
    from rp1_monitor.desktop_ledger import delivery_text, wireless_review_text

    a, b = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    a.save_wifi(dict(wireless(), gateway=dict(sent=5, received=5), report_id="prior"))
    a.save_wifi(wireless("SYS-015", "已中断"))
    a.save_wifi(wireless("SYS-014", "有丢包"))
    sync_desk(a, robot)
    sync_desk(b, robot)
    b.save_estop_pairing(SN, "pass")
    ledger_sync.record_local(b, SN)
    platform = Platform(unified=True)
    call = platform.call
    sent = []
    supported = type(contract) is int and contract == 1

    def exchange(method, path, **kwargs):
        result = call(method, path, **kwargs)
        if method == "GET" and contract is not None:
            return dict(result, wireless_report_contract=contract)
        if path.endswith("/unified-submissions"):
            body = kwargs["payload"]
            sent.append(body)
            if supported:
                records = body["wireless_records"]
                assert ledger_evidence.digest(ledger_evidence.encode(records)) == body["wireless_digest"]
                assert "PRIVATE_" not in str(records) and "environment" not in str(records)
                assert [wifi_archive.validate(item["record"], SN, "RP-1") for item in records] == [
                    r["measurement_id"] for r in a.wifi_history(SN)]
                assert {item["origin"] for item in records} == {"robot"}
                assert [item["record"]["report_id"] for item in records] == [None, None, "prior"]
                links = {}
                for item in records:
                    row = item["record"]
                    links.setdefault(row["code"], dict(origin="archive", measurement_id=row["measurement_id"],
                                                       saved=row["saved"], verdict=row["verdict"]))
                result.update(wireless_digest=body["wireless_digest"], wireless_links=links)
        return result

    monkeypatch.setattr(platform, "call", exchange)
    state = ledger_sync.sync_backend(b, platform, SN)
    preview = wireless_review_text(state["wireless_review"])
    assert "SYS-014 2 条" in preview and "SYS-015 1 条" in preview and "机器人摘要 3 条" in preview
    assert ("平台未声明" in preview) is (not supported)
    assert not ledger_evidence.items(b, SN)["wifi_tests"]
    assert "机器人摘要" in b.export_test_report(SN, tmp_path).read_text()
    backup = dict(complete=True, fingerprint="a" * 64,
                  tables_digest=ledger_evidence.digest(ledger_evidence.encode(ledger_evidence.items(b, SN))))
    receipt = ledger_sync.final_submit(b, platform, SN, tester="张三", uploader="李四", backup=backup,
                                       expected=ledger_sync.review_basis(state),
                                       acknowledged=[r["row_key"] for r in state["readiness"]["pending"]])
    assert len(sent) == 1 and not set(receipt["wireless_links"] if supported else ()) & {
        r["row_key"] for r in receipt["report_rows"]}
    if supported:
        assert "SYS-014 不通过" in delivery_text(receipt) and "SYS-015 已中断" in delivery_text(receipt)
    else:
        assert "wireless_records" not in sent[0] and "wireless_digest" not in sent[0]


def test_wireless_conflicting_summary_is_not_hidden_or_repackaged_as_original(tmp_path, desks, monkeypatch):
    import json

    from rp1_monitor import wifi_archive
    from rp1_monitor.inspection import wireless_records

    a, _ = desks
    a.save_wifi(wireless())
    sync_desk(a, Robot(tmp_path / "robot", monkeypatch))
    record, = wireless_records(a.db, SN, "RP-1")
    assert record["origin"] == "local"
    assert not wireless_records(a.db, SN, "other")
    assert not wireless_records(a.db, "OTHER", "RP-1")
    bad = dict(record["record"], dhcp_ms=42)
    bad["sha256"] = wifi_archive.digest(bad)
    with a.db:
        a.db.execute("UPDATE robot_wifi_cache SET payload=?", (json.dumps(bad),))
    with pytest.raises(ValueError, match="原件"):
        a.wifi_history(SN)
    with pytest.raises(ValueError, match="原件"):
        wireless_records(a.db, SN, "RP-1")
    platform = Platform(unified=True)
    assert not ledger_sync.sync_backend(a, platform, SN)["problems"]
    with a.db:
        a.db.execute("UPDATE wifi_tests SET payload=payload || ' '")
    with pytest.raises(ValueError, match="校验异常"):
        wireless_records(a.db, SN, "RP-1")


def test_wireless_second_station_changed_after_review_prevents_submission(tmp_path, desks, monkeypatch):
    a, b = desks
    robot = Robot(tmp_path / "robot", monkeypatch)
    a.save_wifi(wireless())
    sync_desk(a, robot)
    sync_desk(b, robot)
    platform = Platform(unified=True)
    call = platform.call

    def exchange(method, path, **kwargs):
        result = call(method, path, **kwargs)
        return dict(result, wireless_report_contract=1) if method == "GET" else result

    monkeypatch.setattr(platform, "call", exchange)
    state = ledger_sync.sync_backend(b, platform, SN)
    with b.db:
        b.db.execute("DELETE FROM robot_wifi_cache")
    with pytest.raises(ledger_sync.LedgerSyncError, match="无线关联"):
        ledger_sync.final_submit(b, platform, SN, acknowledged=[], expected=ledger_sync.review_basis(state))
    assert not platform.submissions


def test_unified_uses_confirmed_facts_and_never_falls_back_to_report_only(desks):
    store, _ = desks
    platform = Platform(unified=True)
    store.save_estop_pairing(SN, "pass")
    ledger_sync.record_local(store, SN)
    state = ledger_sync.sync_backend(store, platform, SN)
    pending = [row["row_key"] for row in state["readiness"]["pending"]]
    backup = dict(complete=True, fingerprint="a" * 64,
                  tables_digest=ledger_evidence.digest(ledger_evidence.encode(ledger_evidence.items(store, SN))))
    options = dict(tester="张三", uploader="李四", acknowledged=pending, backup=backup,
                   expected=ledger_sync.review_basis(state))
    platform.unified = False
    legacy = ledger_sync.review_basis(ledger_sync.sync_backend(store, platform, SN))
    with pytest.raises(ledger_sync.LedgerSyncError, match="升级"):
        ledger_sync.final_submit(store, platform, SN, **(options | {"expected": legacy}))
    platform.unified = True
    with pytest.raises(ledger_sync.LedgerSyncError, match="原件备份"):
        ledger_sync.final_submit(store, platform, SN, **(options | {"backup": dict(backup, complete=False)}))
    store.save_estop_pairing(SN, "fail")
    with pytest.raises(ledger_sync.LedgerSyncError, match="实测原件已变化"):
        ledger_sync.final_submit(store, platform, SN, **options)
    assert not platform.submissions
    assert not any(path.endswith("-submissions") for _, path in platform.calls)


@pytest.mark.parametrize("problem", ["archive", "overall", "child", "duplicate"])
def test_unified_bad_receipt_and_retry_do_not_publish_twice(desks, monkeypatch, problem):
    store, _ = desks
    platform = Platform(unified=True)
    store.save_estop_pairing(SN, "pass")
    ledger_sync.record_local(store, SN)
    state = ledger_sync.sync_backend(store, platform, SN)
    backup = dict(complete=True, fingerprint="a" * 64,
                  tables_digest=ledger_evidence.digest(ledger_evidence.encode(ledger_evidence.items(store, SN))))
    options = dict(tester=" 张三 ", uploader="李四", backup=backup, expected=ledger_sync.review_basis(state),
                   acknowledged=[row["row_key"] for row in state["readiness"]["pending"]])
    original = platform.call
    keys = []

    def incomplete(method, path, **kwargs):
        reply = original(method, path, **kwargs)
        if path.endswith("/unified-submissions"):
            keys.append(kwargs["key"])
            if len(keys) == 1:
                if problem == "overall":
                    return dict(reply, overall="通过")
                if problem == "child":
                    return dict(reply, report_rows=[dict(row, display="通过") if row["row_key"] == "SYS-001" else row
                                                    for row in reply["report_rows"]])
                if problem == "duplicate":
                    return dict(reply, report_rows=[reply["report_rows"][1], *reply["report_rows"][1:]])
                return dict(reply, archive_id=None)
        return reply

    monkeypatch.setattr(platform, "call", incomplete)
    with pytest.raises(ledger_sync.LedgerSyncError, match="回执"):
        ledger_sync.final_submit(store, platform, SN, **options)
    assert not ledger_sync.last_receipt(store, SN)
    result = ledger_sync.final_submit(store, platform, SN, **options)
    assert keys[0] == keys[1] and len(platform.submissions) == 1
    assert result["archive_id"] and result["tester_name"] == "张三"


@pytest.mark.parametrize("later", ["不通过", "通过", "中断", "待复核"])
def test_all_rows_use_the_latest_instant_even_after_stale_replay_and_clock_skew(later):
    core = ledger_sync.core
    cycle = core.cycle_id_for(SN)
    keys = {f"SYS-{i:03}" for i in range(1, 16)} | set(core.BOARD_ROWS) | {
        "SYS-010/walking", "SYS-010/running", "SYS-013/left", "SYS-013/right", "SYS-006/zero_reference"}
    facts = []
    expected = {}
    for key in keys:
        late = entry(key, "late", later, "2026-12-10T00:00:00.000002Z", kind="ros2")
        early = entry(key, "early", "不通过" if later == "通过" else "通过", "2026-12-10T08:00:00.000001+08:00")
        new = ledger_sync.from_v1(late, cycle)
        old = core.make_event(sn=SN, cycle_id=cycle, row_key=key, origin="other", kind="manual", operator="test",
                              verdict=early["row"]["verdict"], hlc=[2000000000000, 0, "other"],
                              summary={"entry": early, "sn_reconciliation": {"original": "old-sn"}},
                              evidence=["1" * 64, "2" * 64])
        replay = core.make_event(sn=SN, cycle_id=cycle, row_key=key, origin="replay", kind="manual", operator="test",
                                 verdict=old["verdict"], hlc=[2100000000000, 0, "replay"],
                                 parents=[new["event_id"]], summary={"entry": early})
        facts.extend([old, new, replay])
        expected[key] = new["event_id"]
    for events in (facts, reversed(facts), core.merge(facts, facts).values()):
        projected = core.project(events, cycle)
        assert {k: s["head"] for k, s in projected.items()} == expected
        assert {s["verdict"] for s in projected.values()} == {later}


def test_remote_comparison_downloads_even_same_verdict_and_confirms_new_failure(desks):
    a, b = desks
    platform = Platform(unified=True)
    later = [entry(key, "late-" + key, "不通过", "2026-12-10T11:00:00+08:00")
             for key in ("SYS-007", "SYS-012")]
    later.append(entry("SYS-002", "late-light", "通过", "2026-12-10T11:00:00+08:00"))
    early = [entry(key, "old-" + key, result) for key, result in [("SYS-007", "通过"), ("SYS-012", "不通过"), ("SYS-002", "通过")]]
    ledger_sync.record_entries(a, SN, later, origin="A", operator="")
    ledger_sync.sync_backend(a, platform, SN)
    ledger_sync.record_entries(b, SN, early, origin="B", operator="")
    preview = ledger_sync.sync_backend(b, platform, SN, defer_comparison=True)
    assert len(preview["comparison_ids"]) == 3
    assert len(preview["conflicts"]) == 1
    state = ledger_sync.sync_backend(b, platform, SN)
    assert not state["comparison_ids"] and not state["conflicts"]
    assert preview["basis_digest"] == state["basis_digest"]
    assert ledger_sync.review_basis(preview) != ledger_sync.review_basis(state)
    assert len(platform.events) == 6
    assert next(r for r in state["rows"] if r["row_key"] == "SYS-002")["source_station"] == "A"
    for row in state["rows"]:
        if row["row_key"] in {"SYS-007", "SYS-012"}:
            assert row["original"] == "不通过" and row["display"] == "需复测"
            assert row["source_station"] == "A"
    pending = [r["row_key"] for r in state["readiness"]["pending"]]
    backup = dict(complete=True, fingerprint="b" * 64,
                  tables_digest=ledger_evidence.digest(ledger_evidence.encode(ledger_evidence.items(b, SN))))
    options = dict(acknowledged=pending, note="测试", tester="张三", uploader="李四", backup=backup)
    with pytest.raises(ledger_sync.LedgerSyncError, match="确认期间"):
        ledger_sync.final_submit(b, platform, SN, expected=ledger_sync.review_basis(preview), **options)
    receipt = ledger_sync.final_submit(b, platform, SN, expected=ledger_sync.review_basis(state), **options)
    assert next(r for r in receipt["report_rows"] if r["row_key"] == "SYS-007")["display"] == "需复测"
    again = ledger_sync.sync_backend(a, platform, SN)
    assert again["selection_digest"] == state["selection_digest"]
    assert not ledger_sync.record_entries(a, SN, early, origin="A", operator="")


def test_board_reconciliation_does_not_override_a_newer_failed_assessment(desks):
    a, b = desks
    core = ledger_sync.core
    cycle = core.cycle_id_for(SN)
    old = entry("SYS-001", "old", "通过")
    corrected = core.make_event(sn=SN, cycle_id=cycle, row_key="SYS-001", kind="manual", operator="test",
                                origin="correction", verdict="通过", hlc=[2200000000000, 1, "fix"],
                                evidence=["a" * 64, "b" * 64], summary={"entry": old, "sn_reconciliation": {}})
    ledger_sync.save_events(a, [corrected])
    failed = passing_board()
    for item in failed:
        item["observed_at"] = "2026-12-01T09:00:00+08:00"
        item["row"]["board_assessed_at"] = "2026-12-10T09:00:00+08:00"
        if item["row_key"] in {"SYS-001", "SYS-001/RP001"}:
            item["row"]["verdict"] = "不通过"
    events = ledger_sync.record_entries(a, SN, failed, origin="new", operator="", seen_ids=set())
    assert len(events) == 18
    ledger_sync.save_events(b, [*events, corrected])
    for desk in desks:
        state = ledger_sync.status(desk, SN)
        assert not state["conflicts"] and state["board_batch"] == "a" * 64
        assert state["subitem_verdicts"]["SYS-001/RP001"] == "不通过"
        assert verdicts(desk)["SYS-001"] == "不通过"
        assert state["event_count"] == 19


def test_late_note_edit_cannot_promote_old_pass_in_robot_or_reopened_cycle(tmp_path, desks):
    from rp1_monitor import robot_result_sync

    a, _ = desks
    edited = entry("SYS-007", "edited", "通过", "2026-12-12T08:00:00+08:00")
    edited["row"].update(tested_at="2026-12-10T08:00:00+08:00", notes="补备注")
    failed = entry("SYS-007", "failed", "不通过", "2026-12-11T08:00:00+08:00")
    for index, inputs in enumerate(([failed, edited], [edited, failed])):
        home = tmp_path / str(index)
        (home / remote._LATEST_DIRECTORY).parent.mkdir(parents=True)
        assert remote._merge_latest(home, "RP-1", SN, inputs) == [failed]
        assert not robot_result_sync._newer(edited, failed)
    ledger_sync.remember_cycle(a, SN, SN + "#2", "OPEN", "2026-12-11T00:00:00+08:00")
    created = ledger_sync.record_entries(a, SN, [edited, failed], origin="A", operator="")
    assert [e["legacy_record_id"] for e in created] == ["failed"]


def test_local_manual_record_imported_last_cannot_overwrite_newer_failure(desks, monkeypatch):
    from rp1_monitor import factory_store, factory_traceability, robot_result_sync

    store, _ = desks
    with store.db:
        store.db.execute("INSERT INTO robot_sample_binding(robot_id,sample_id) VALUES(?,?)", ("RP-1", SN))
    for at, result in [("2026-12-11T08:00:00+08:00", "fail"), ("2026-12-10T08:00:00+08:00", "pass")]:
        monkeypatch.setattr(factory_store, "_now", lambda: at)
        store.save_estop_pairing(SN, result)
    row = next(r for r in store.report_rows(SN) if r["row_key"] == "SYS-012")
    assert row["verdict"] == "不通过"
    monkeypatch.setattr(factory_traceability, "now", lambda: "2026-12-12T08:00:00+08:00")
    store.save_report_edits(SN, [dict(row_key="SYS-012", source_token=row["source_token"],
                                     fields={"notes": "补备注"}, reason="隔离测试")])
    check = next(e for e in robot_result_sync._entries(store, SN, "RP-1") if e["row_key"] == "SYS-012")
    assert check["row"]["tested_at"] == "2026-12-11T00:00:00+00:00"
    assert check["observed_at"] == "2026-12-12T00:00:00+00:00"


def test_restored_robot_cache_compares_real_times_in_both_directions(desks):
    from rp1_monitor.robot_result_sync import _remember

    a, b = desks
    for desk, verdict, measured in ((a, "通过", "2026-12-01T08:00:00Z"), (b, "不通过", "2026-12-02T08:00:00Z")):
        record = entry("SYS-012", verdict, verdict, "2026-12-03T08:00:00Z" if desk is a else measured)
        record["row"]["tested_at"] = measured
        with desk.db:
            desk.db.execute("INSERT INTO robot_sample_binding(robot_id,sample_id) VALUES(?,?)", ("RP-1", SN))
            _remember(desk, SN, {"SYS-012": record})
    old, new = (ledger_evidence.items(d, SN) for d in desks)
    ledger_evidence.merge(a, SN, [new], {})
    ledger_evidence.merge(b, SN, [old], {})
    for desk in desks:
        assert next(r for r in desk.report_rows(SN) if r["row_key"] == "SYS-012")["verdict"] == "不通过"
