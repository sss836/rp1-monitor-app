"""Two desktops, one robot archive and a fake platform: union, reimage restore, final submission.

The robot side runs the real runtime code against a temporary home; the platform is an
in-memory stand-in that applies the same ledger rules. No hardware or network access.
"""

import shutil
from contextlib import closing

import pytest
from fakes.fake_ledger import LedgerPlatform as Platform

from rp1_monitor import collector_runtime as remote
from rp1_monitor import ledger_sync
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
    passed = [entry(code, "r-" + code, "通过") for code, _ in ledger_sync.PROJECT_ROWS
              if code not in {"SYS-011", "SYS-007", "SYS-008"}]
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
    receipt = ledger_sync.final_submit(a, platform, SN, acknowledged=["SYS-007"], note="执行者确认")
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

    app, platform = fake_mfg_backend(), Platform()
    add_ledger_routes(app, platform)
    service = NativePlatformService(tmp_path / "private")
    with run_fake(app) as url:
        try:
            service.operation("configure", {"url": url, "allow_http": True, "system": "MFG", "workstation_type": "MFG"})
            service.operation("login", app.state.account)
            with closing(service._records_store()) as store:
                store.set_model_dof(SN, 28)
                ledger_sync.record_entries(store, SN, [entry(code, "r-" + code, "通过") for code, _ in ledger_sync.PROJECT_ROWS
                                                       if code not in {"SYS-011", "SYS-007"}], origin="PC-01", operator="")
            synced = service.operation("ledger_sync", {"sn": SN})["ledger"]
            assert synced["unsent"] == 0 and len(platform.events) == 11
            assert [row["row_key"] for row in synced["readiness"]["pending"]] == ["SYS-007"]
            with pytest.raises(NativePlatformError) as error:
                service.operation("ledger_final_submit", {"sn": SN, "acknowledged_rows": []})
            assert error.value.code == "ledger_ack_mismatch" and "重新确认" in error.value.message
            done = service.operation("ledger_final_submit", {"sn": SN, "acknowledged_rows": ["SYS-007"], "note": "确认"})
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
