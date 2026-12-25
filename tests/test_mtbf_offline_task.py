"""Synthetic sources only. Exercise the actual bundled recorder with real SQLite files."""

import hashlib
import io
import json
import time
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from test_desktop_platform import app  # noqa: F401
from test_mtbf_sync import CONTEXT, PLAN, ROBOT, SEGMENT, Platform, Robot, identity, run_events

from rp1_monitor import mtbf_boot, mtbf_result
from rp1_monitor import mtbf_events as core
from rp1_monitor import mtbf_flow as flow
from rp1_monitor import mtbf_offline as offline
from rp1_monitor import mtbf_sync as sync
from rp1_monitor.factory_store import FactoryStore

ACCOUNT = "https://rd.invalid/1"
START = {"source": "rosout", "node": "inference_node", "message": "Inference started", "level": 20}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    bundle = Path(__file__).parents[1] / "src/rp1_monitor/data/collector-bundle.zip"
    with zipfile.ZipFile(bundle) as z:
        with zipfile.ZipFile(
            io.BytesIO(z.read(next(n for n in z.namelist() if "rp1_monitor_robot-" in n)))
        ) as w:
            w.extractall(tmp_path / "pkg")
    monkeypatch.syspath_prepend(str(tmp_path / "pkg"))
    from rp1_robot.mtbf_journal import MtbfJournal
    from rp1_robot.mtbf_runs import MtbfRunRecorder

    robot = Robot(tmp_path / "robot")
    base = tmp_path / "managed"
    base.mkdir()
    (base / "installation.json").write_text(json.dumps(dict(robot_id=ROBOT, sample_sn="SN-1")))

    def new():
        return MtbfRunRecorder(
            base / "state/mtbf-segments",
            ROBOT,
            "ros2",
            lambda: {},
            MtbfJournal(robot.directory, ROBOT),
            reserve_bytes=0,
        )

    monkeypatch.setattr(sync, "station_journal", robot.exchange)
    return new, robot


def cmd(task, op):
    return dict(robot_id=ROBOT, sn="SN-1", plan_code=PLAN, last_id=task["ids"][-1], op=op)


def test_offline_restart_switch_take_and_reopen(setup, monkeypatch, tmp_path):
    new, robot = setup
    with closing(new()) as rec:
        rec.record_event(
            {**START, "message": "Robot rp1, config a.yaml, initial policy walk, 4 entries"}
        )
        rec.start_task(identity(SEGMENT))
        rec._started_monotonic -= 10
        rec.capture()
        assert rec.list()["offline_task"]["policies"] == ["a.yaml / walk"]
    with closing(new()) as rec:
        assert rec.active is None and rec.list()["offline_task"]
        rec.record_event({**START, "source_at": {"sec": 2, "nanosec": 1}})
        rec.record_event({**START, "node": "not_inference"})
        assert not rec.active
        rec.record_event(START)
        rec.record_event(START)
        assert rec.active["action"] == "PENDING"
        rec.record_event({**START, "message": "Policy DanceV3, entry tango"})
        rec.record_event({**START, "message": "Policy DanceV3, entry tango"})
        task = rec.list()["offline_task"]
        assert len(task["ids"]) == 3 and task["policies"][-1] == "DanceV3 / tango"
        rec.record_event({**START, "message": "Inference stopped"})
        rec.record_event(START)
        task = rec.list()["offline_task"]
        assert len(task["ids"]) == 4
        fail = [True]

        def calls(ctx, query):
            if query["op"] == "list":
                return rec.list()
            if query["op"] == "task":
                return rec.task_op(query["segment_id"], query["run"])
            if query["op"] == "save":
                if fail[0]:
                    raise sync.MtbfSyncError("copy", "断线")
                path = rec.data_path(query["segment_id"])
                return dict(
                    path=str(path),
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    bytes=path.stat().st_size,
                )
            raise AssertionError(query)

        monkeypatch.setattr(sync, "station_runs", calls)
        req = dict(
            cmd(task, ""),
            task_op="take",
            task_id=SEGMENT,
            actor="A",
            choices={i: dict(action="DANCE", policy="dance") for i in task["ids"]},
        )
        with closing(FactoryStore(tmp_path / "stationA")) as store:
            sync.ensure(store)
            with pytest.raises(sync.MtbfSyncError, match="断线"):
                offline.operate(store, CONTEXT, req, "https://rd.invalid", "")
        rec.record_event(START)
        assert rec.active
        fail[0] = False
        with closing(FactoryStore(tmp_path / "stationB")) as store:
            sync.ensure(store)
            with pytest.raises(sync.MtbfSyncError):
                offline.operate(store, CONTEXT, req, "https://rd.invalid", "")
            req["last_id"] = rec.active["segment_id"]
            req["choices"][req["last_id"]] = dict(action="STAND_IDLE", policy="stand")
            receipt = offline.operate(store, CONTEXT, req, "https://rd.invalid", "")
            assert receipt["retrieved"] == 5
            assert store.db.execute("SELECT count(*) FROM mtbf_copies").fetchone()[0] == 5
            assert len(core.project(robot.lines())) == 5
            assert store.db.execute("SELECT count(*) FROM mtbf_auto_segments").fetchone()[0] == 5
        rec.record_event(START)
        assert not rec.list()["offline_task"] and not rec.active
    with closing(new()) as rec:
        rec.record_event(START)
        assert not rec.active
        assert len(rec.list()["segments"]) == 5
        with closing(FactoryStore(tmp_path / "stationC")) as other:
            sync.ensure(other)
            sync.save_events(other, robot.lines(), on_robot=True)
            offline.recover(other, rec.list()["confirmed"], ROBOT, "SN-1", "https://rd.invalid", "")
            assert other.db.execute("SELECT count(*) FROM mtbf_auto_segments").fetchone()[0] == 0
            rows = core.project(robot.lines())
            flow.decorate(other, rows, "", PLAN, "SN-1")
            assert {r["policy"] for r in rows} == {"dance", "stand"}
            assert not other.db.execute("SELECT * FROM mtbf_flow").fetchall()


def test_unclean_power_loss_waits_for_real_stream(setup):
    new, robot = setup
    rec = new()
    rec.start_task(identity(SEGMENT))
    rec._started_monotonic -= 23
    rec._next_health = 0
    rec.capture()
    rec.connection.close()
    rec._owner.close()
    with closing(new()) as rec:
        first = core.project(robot.lines())[0]
        assert first["state"] == "observer_restarted" and 23 <= first["duration_seconds"] < 25
        assert not rec.active
        now = time.monotonic()
        stamp = [now]
        rec.policy_frame = lambda: stamp[0]
        for _ in range(5):
            rec.capture()
        assert not rec.active
        for i in range(1, 4):
            stamp[0] = time.monotonic()
            rec.capture()
        assert rec.active and rec.active["action"] == "PENDING"
        task = rec.list()["offline_task"]
        rec.task_op(SEGMENT, cmd(task, "pause"))
    with closing(new()) as rec:
        rec.record_event(START)
        assert not rec.active
        rec.task_op(SEGMENT, cmd(task, "resume"))
        assert rec.active


def test_user_unit_and_identity_guards(tmp_path, monkeypatch, setup):
    from types import SimpleNamespace

    calls = []

    def run(args, **kw):
        calls.append(args)
        return SimpleNamespace(stdout="yes" if args[0] == "loginctl" else "enabled")

    monkeypatch.setattr(mtbf_boot.subprocess, "run", run)
    assert mtbf_boot.prepare(tmp_path, tmp_path)["ready"]
    assert all("sudo" not in args and "start" not in args for args in calls)
    assert "ConditionPathExists=" in mtbf_boot.UNIT
    compile(mtbf_boot.LAUNCH, "boot", "exec")
    new, _ = setup
    with closing(new()) as rec:
        with pytest.raises(ValueError):
            rec.start_task(identity(SEGMENT, sn="WRONG"))
        rec.start_task(identity(SEGMENT))
        task = rec.list()["offline_task"]
        with pytest.raises(ValueError):
            rec.task_op(SEGMENT, dict(cmd(task, "prepare"), sn="WRONG"))
        assert rec.active
        rec.task_op(SEGMENT, cmd(task, "prepare"))
        with pytest.raises(ValueError):
            rec.task_op(SEGMENT, dict(cmd(task, "ack"), receipts=[]))
        assert rec.list()["offline_task"]


class Research(Platform):
    def __init__(self):
        super().__init__(PLAN)
        self.plans[0]["serial_number"] = "SN-1"
        self.workflow = []
        self.data = b""
        self.approved = False

    def call(self, method, path, payload=None, key=None, body=None):
        if path.endswith("/plans"):
            return {"items": self.plans, "workflow_version": 1}
        if "/workflow" in path:
            if method == "POST":
                assert payload["event_id"] == core.compute_id(payload)
                assert payload not in self.workflow
                self.workflow.append(payload)
                return {"accepted": payload["event_id"]}
            return {
                "items": self.workflow,
                "statistics": dict(
                    sn="SN-1",
                    plan_code=PLAN,
                    approved=self.approved,
                    revision="r2",
                    pending=int(not self.approved),
                    failures=2,
                    exposure_seconds=72000,
                ),
            }
        if "/evidence/" in path:
            args = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
            if body:
                assert int(args["offset"]) == len(self.data)
                assert hashlib.sha256(body).hexdigest() == args["chunk_sha256"]
                self.data += body
            return dict(
                sha256=args["sha256"],
                bytes=int(args["bytes"]),
                end_event=args["end_event"],
                offset=len(self.data),
                verified=hashlib.sha256(self.data).hexdigest() == args["sha256"],
            )
        return super().call(method, path, payload, key)


def test_two_station_repair_retest_stats_and_raw(tmp_path, monkeypatch):
    api = Research()
    raw = b"test offline evidence"
    sha = hashlib.sha256(raw).hexdigest()
    path = tmp_path / f"{SEGMENT}.{sha[:12]}.sqlite"
    path.write_bytes(raw)
    monkeypatch.setattr(flow, "CHUNK", 4)
    first = run_events(SEGMENT, minutes=20, end="normal", action="PENDING")
    first[-1]["data"]["raw"] = {"sha256": sha, "bytes": len(raw)}
    first[-1]["event_id"] = core.compute_id(first[-1])
    second = run_events(str(uuid4()), end="normal")
    third = run_events(str(uuid4()), minutes=5, end="normal")

    from datetime import timedelta

    from rp1_monitor import mtbf_auto

    for events, shift in ((first, 20), (second, 8)):
        for e in events:
            e["at"] = (core.parse_at(e["at"]) - timedelta(minutes=shift)).isoformat()
            e["event_id"] = core.compute_id(e)

    def exchange(db, account=ACCOUNT):
        return sync.sync_backend(db, api, plan_codes=[PLAN], account=account, explicit=True)

    def step(db, kind, data, acct=ACCOUNT):
        row = flow.segment(db, SEGMENT)
        h = flow.history(db, SEGMENT, flow.owner(acct))
        return flow.append(
            db,
            dict(row, previous=h[-1]["event_id"] if h else "", actor="test", kind=kind, data=data),
            acct,
        )

    with closing(FactoryStore(tmp_path / "a")) as db:
        sync.ensure(db)
        sync.save_events(db, first + second + third)
        sync.remember_copy(
            db,
            ROBOT,
            dict(segment_id=SEGMENT, sha256=sha, length=len(raw), copy_kind="run"),
            dict(path=str(path), sha256=sha, bytes=len(raw)),
        )
        with db.db:
            mtbf_auto.enroll(db, first[0], "https://rd.invalid", ACCOUNT)
            part = dict(
                task_id=SEGMENT,
                ordinal=1,
                observed="walk",
                policy="walk",
                action="WALK_UNLOADED",
                actor="operator",
                station=db.desktop_origin,
                sha256=sha,
            )
            db.db.execute("INSERT INTO mtbf_parts VALUES(?,?)", (SEGMENT, json.dumps(part)))
            flow.seed(db, SEGMENT, flow.owner(ACCOUNT))
        step(db, "assign", dict(action="DANCE", policy="dance-v3"))
        target = flow.segment(db, SEGMENT)
        mtbf_result.save(
            db,
            dict(
                target,
                answer=dict(
                    has_issue=True, repair=True, cause="软件", phenomenon="synthetic", log=""
                ),
            ),
        )
        flow.seed(db, SEGMENT, flow.owner(ACCOUNT))
        db.db.commit()
        exchange(db)
        assert api.data == raw and len(api.workflow) == 3
        assert core.project(first)[0]["action"] == "PENDING"
        exchange(db)
        assert len(api.workflow) == 3
    acct = "https://rd.invalid/2"
    with closing(FactoryStore(tmp_path / "b")) as db:
        exchange(db, acct)
        view = sync.view(db, plan_code=PLAN, account=acct, explicit=True)
        row = next(s for s in view["segments"] if s["segment_id"] == SEGMENT)
        assert row["workflow_state"] == "待维修" and row["action"] == "DANCE"
        assert view["summary"]["issues"] == 1 and view["workflow"]["statistics"]["mtbf"] is None

        def check(test, passed):
            step(
                db,
                "retest",
                dict(
                    note="checked",
                    test_id=test[0]["segment_id"],
                    test_end=test[-1]["event_id"],
                    passed=passed,
                ),
                acct,
            )

        with pytest.raises(sync.MtbfSyncError):
            check(second, True)
        monkeypatch.setattr(
            sync,
            "_now",
            lambda: (core.parse_at(second[0]["at"]) - timedelta(minutes=1)).isoformat(),
        )
        step(db, "repair", dict(note="repair #1"), acct)
        assert (PLAN, "SN-1") in flow.pending_scopes(db, "https://rd.invalid", acct)
        check(second, False)
        monkeypatch.setattr(
            sync, "_now", lambda: (core.parse_at(third[0]["at"]) - timedelta(minutes=1)).isoformat()
        )
        step(db, "repair", dict(note="repair #2"), acct)
        with pytest.raises(sync.MtbfSyncError):
            check(second, True)
        check(third, True)
        api.approved = True
        exchange(db, acct)
        stats = sync.view(db, plan_code=PLAN, account=acct, explicit=True)["workflow"]["statistics"]
        assert stats["mtbf"] == 10
    with closing(FactoryStore(tmp_path / "a")) as db:
        exchange(db)
        assert flow.state(flow.history(db, SEGMENT, flow.owner(ACCOUNT))) == "复测通过"
        assert len(api.workflow) == 7


def test_reconnected_desktop_recovers_waiting_task_and_confirms_action(
    setup,
    tmp_path,
    monkeypatch,
    app,  # noqa: F811
):
    from rp1_monitor import mtbf_identity
    from rp1_monitor.desktop_mtbf import MtbfPanel
    from rp1_monitor.platform_workspace import NativePlatformService

    new, _ = setup
    with closing(new()) as rec:
        rec.start_task(identity(SEGMENT))
    with (
        closing(new()) as rec,
        closing(
            NativePlatformService(tmp_path / "pc", factory_directory=tmp_path / "archive")
        ) as service,
    ):
        rec.record_event(START)
        rec.record_event({**START, "message": "Policy Jump-2, entry leap"})
        task = rec.list()["offline_task"]
        rec.task_op(SEGMENT, cmd(task, "interrupt"))

        def runs(ctx, query):
            if query["op"] == "list":
                return rec.list()
            if query["op"] == "task":
                return rec.task_op(SEGMENT, query["run"])
            if query["op"] == "save":
                path = rec.data_path(query["segment_id"])
                return dict(
                    path=str(path),
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    bytes=path.stat().st_size,
                )
            raise AssertionError(query)

        monkeypatch.setattr(sync, "station_runs", runs)
        monkeypatch.setattr(
            mtbf_identity,
            "resolve_robot_identity",
            lambda ctx: dict(sn="SN-1", robot_id=ROBOT, conflict=False, source="collector"),
        )

        def request(op, p, done):
            reply = service.operation(op, dict(p, local_only=True, auto_site="https://rd.invalid"))
            done(reply)
            return True

        panel = MtbfPanel(request, lambda: CONTEXT, lambda: False)
        panel.timer.stop()
        panel.sync()
        assert panel.selected_plan() == PLAN and panel.end_button.isEnabled()
        assert panel.end_button.text() == "取出上一段记录"
        from rp1_monitor import desktop_mtbf_flow

        def take(parent, t, rows, actor):
            assert len(rows) == len(t["ids"])
            return dict(
                actor="B",
                choices={
                    i: dict(action="STAND_IDLE", policy=label or "initial")
                    for i, label in zip(t["ids"], t["policies"])
                },
            )

        monkeypatch.setattr(desktop_mtbf_flow, "confirm_take", take)
        panel.end_button.click()
        assert not rec.list()["offline_task"] and panel.assign_button.isEnabled()
        assert panel._selection()["part"]["policy"] == "Jump-2 / leap"
        assert panel._selection()["action"] == "STAND_IDLE"
        row = panel._selection()
        service.operation(
            "mtbf_flow",
            dict(row, kind="assign", actor="engineer", data=dict(action="DANCE", policy="Jump-2")),
        )
        panel.sync()
        assert panel._selection()["action"] == "DANCE"
        panel.close()
        panel.deleteLater()


def test_conflicting_assignment_does_not_block_new_runs_and_requires_exact_heads(tmp_path):
    class Fork(Research):
        conflict = None

        def call(self, method, path, payload=None, key=None, body=None):
            if path.endswith("/workflow/conflicts"):
                self.conflict = payload
                return {"conflict_id": payload["conflict_id"]}
            if path.endswith("/workflow/resolve"):
                assert self.conflict and payload["remote_head"] == self.conflict["remote_head"]
                assert payload["decision"] == "remote"
                return dict(conflict_id=payload["conflict_id"], items=self.conflict["remote"])
            return super().call(method, path, payload, key, body)

    api = Fork()
    first = run_events(SEGMENT, end="normal")
    later = run_events(str(uuid4()), end="normal")
    with closing(FactoryStore(tmp_path / "pc")) as db:
        sync.ensure(db)
        sync.save_events(db, first + later)

        def submit(i):
            return flow.append(
                db,
                dict(
                    flow.segment(db, i),
                    kind="assign",
                    actor="A",
                    data=dict(policy="walk-v2", action="WALK_UNLOADED"),
                ),
                ACCOUNT,
            )

        local = submit(SEGMENT)
        remote = dict(local, actor="B", data=dict(policy="dance", action="DANCE"))
        remote["event_id"] = core.compute_id(remote)
        api.workflow.append(remote)
        other = submit(later[0]["segment_id"])

        def upload():
            return sync.sync_backend(db, api, plan_codes=[PLAN], account=ACCOUNT, explicit=True)

        assert not upload()["workflow_errors"]
        assert api.workflow == [remote, other] and api.conflict
        view = sync.view(db, plan_code=PLAN, account=ACCOUNT, explicit=True)
        fork = view["workflow"]["conflicts"][0]
        assert fork["merge"] is None and fork["local"] == [local]
        payload = dict(fork, decision="remote", reason="verified")
        with pytest.raises(sync.MtbfSyncError):
            flow.resolve(db, api, ACCOUNT, dict(payload, conflict_id="stale"))
        with pytest.raises(sync.MtbfSyncError):
            flow.resolve(db, api, ACCOUNT, dict(payload, decision="merge"))
        flow.resolve(db, api, ACCOUNT, payload)
        upload()
        assert flow.history(db, SEGMENT, flow.owner(ACCOUNT)) == [dict(remote, synced=True)]
        assert not sync.view(db, plan_code=PLAN, account=ACCOUNT, explicit=True)["workflow"][
            "conflicts"
        ]
        assert json.loads(db.db.execute("SELECT data FROM mtbf_versions").fetchone()[0])[
            "local"
        ] == [local]
        assert api.workflow == [remote, other]


def test_bad_receipt_only_defers_affected_segment(tmp_path):
    from rp1_monitor.factory_bridge import BridgeError

    class Reject(Research):
        offline = True

        def call(self, method, path, payload=None, key=None, body=None):
            if (
                self.offline
                and path.endswith("/events")
                and payload["events"][0]["segment_id"] == SEGMENT
            ):
                raise BridgeError("mtbf_conflict", 409)
            return super().call(method, path, payload, key, body)

    api = Reject()
    first = run_events(SEGMENT, end="normal")
    next_id = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    second = run_events(next_id, end="normal")
    with closing(FactoryStore(tmp_path / "pc")) as db:
        sync.ensure(db)
        sync.save_events(db, first + second)

        def upload():
            return sync.sync_backend(db, api, plan_codes=[PLAN], account=ACCOUNT, explicit=True)

        result = upload()
        assert len(result["workflow_errors"]) == 1 and result["pushed"] == len(second)
        assert {e["segment_id"] for _, e in api.rows} == {next_id}
        api.offline = False
        assert upload()["pushed"] == len(first)
        assert upload()["pushed"] == 0


def test_issue_merge_keeps_both_notes_but_not_different_outcomes():
    a = dict(
        kind="report",
        previous="p",
        data=dict(has_issue=True, cause="软件", repair=True, phenomenon="first", log=""),
    )
    b = dict(a, data=dict(a["data"], phenomenon="second"))
    assert flow._merge(a, b)["phenomenon"] == "second\nfirst"
    assert flow._merge(a, dict(b, data=dict(b["data"], repair=False))) is None
    assert flow._merge(a, dict(b, previous="other")) is None


def test_failed_start_not_part_of_take_and_gap_fault_keeps_monotonic_time(setup, monkeypatch):
    new, robot = setup
    with closing(new()) as rec:

        def full(*args):
            raise OSError("journal full")

        with monkeypatch.context() as patch:
            patch.setattr(rec.journal, "append", full)
            with pytest.raises(OSError, match="journal full"):
                rec.start_task(identity(SEGMENT))
        assert not rec.list()["offline_task"]
        second = str(uuid4())
        rec.start_task(identity(second))
        now = time.monotonic()
        rec._started_monotonic = now - 12
        rec.policy_frame = lambda: now - 2
        rec.record_event(dict(level=40, message="test fault", source="test"))
        rec.capture(monotonic=now + 2)
        assert not rec.active
        row = core.project(robot.lines())[0]
        assert row["segment_id"] == second and not row["issues"]
        assert row["duration_seconds"] == pytest.approx(10, abs=0.05)
        with monkeypatch.context() as patch:
            patch.setattr(rec.journal, "append", full)
            rec.record_event(START)
        assert rec.list()["offline_task"]["ids"] == [second]


def test_different_account_can_report_and_retry_without_resending_private_copy(tmp_path):
    from rp1_monitor import mtbf_auto

    api = Research()
    first = run_events(SEGMENT, end="normal")
    acct = "https://rd.invalid/2"
    site = "https://rd.invalid"
    with closing(FactoryStore(tmp_path / "shared")) as db:
        sync.ensure(db)
        sync.save_events(db, first)
        with db.db:
            mtbf_auto.enroll(db, first[0], site, ACCOUNT)
            # A local-only file, never associated with a task retrieval.
            db.db.execute(
                "INSERT INTO mtbf_copies VALUES(?,?,?,?,?,?,?)",
                (SEGMENT, "0" * 64, ROBOT, "run", 3, "not-authorized", sync._now()),
            )
        row = flow.segment(db, SEGMENT)
        flow.append(
            db, dict(row, kind="assign", actor="A", data=dict(policy="v4", action="DANCE")), ACCOUNT
        )

        def upload(account, plans=()):
            return sync.sync_backend(
                db, api, plan_codes=plans, account=account, auto_site=site, explicit=True
            )

        assert not upload(ACCOUNT, [PLAN])["workflow_errors"]
        upload(acct, [PLAN])
        assert len(api.workflow) == 1
        answer = dict(has_issue=True, cause="硬件", repair=True, phenomenon="test", log="")
        mtbf_result.save(db, dict(row, answer=answer), account=acct, actor="B")
        assert (PLAN, "SN-1") in flow.pending_scopes(db, site, acct)
        assert not flow.pending_scopes(db, site, ACCOUNT)
        upload(ACCOUNT, [PLAN])
        assert len(api.workflow) == 1
        assert not upload(acct)["workflow_errors"]
        assert api.workflow[-1]["actor"] == "B" and api.workflow[-1]["kind"] == "report"
        assert not flow.pending_scopes(db, site, acct)
        flow.append(
            db,
            dict(
                row,
                kind="repair",
                actor="B",
                previous=api.workflow[-1]["event_id"],
                data=dict(note="fixed"),
            ),
            acct,
        )
        assert not upload(acct)["workflow_errors"]
        assert api.workflow[-1]["kind"] == "repair"
        assert not api.data


def test_retest_must_follow_original_and_repair(tmp_path):
    from datetime import timedelta

    first = run_events(SEGMENT, minutes=20, end="normal")
    overlap = run_events(str(uuid4()), minutes=5, end="normal")
    with closing(FactoryStore(tmp_path / "pc")) as db:
        sync.ensure(db)
        sync.save_events(db, first + overlap)
        row = flow.segment(db, SEGMENT)
        report = dict(kind="report", data=dict(has_issue=True, repair=False))
        verdict = dict(
            test_id=overlap[0]["segment_id"],
            test_end=overlap[-1]["event_id"],
            note="checked",
            passed=True,
        )
        with pytest.raises(sync.MtbfSyncError, match="有效新段"):
            flow.validate(db, row, "retest", verdict, [report])
        row["ended_at"] = (core.parse_at(overlap[0]["at"]) - timedelta(minutes=10)).isoformat()
        repair = dict(kind="repair", data={"note": "done"}, at=sync._now())
        with pytest.raises(sync.MtbfSyncError, match="有效新段"):
            flow.validate(db, row, "retest", verdict, [report, repair])


def test_lost_ack_reconciles_only_confirmed_station_and_isolates_bad_history(
    setup, tmp_path, monkeypatch
):
    new, robot = setup
    with closing(new()) as rec, closing(FactoryStore(tmp_path / "pc")) as db:
        rec.start_task(identity(SEGMENT))
        task = rec.list()["offline_task"]

        def calls(ctx, query):
            op = query["op"]
            if op == "list":
                return rec.list()
            if op == "task":
                answer = rec.task_op(query["segment_id"], query["run"])
                if query["run"]["op"] == "ack":
                    raise sync.MtbfSyncError("lost", "lost reply")
                return answer
            if op == "save":
                path = rec.data_path(query["segment_id"])
                return dict(
                    path=str(path),
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    bytes=path.stat().st_size,
                )
            raise AssertionError(query)

        monkeypatch.setattr(sync, "station_runs", calls)
        req = dict(
            cmd(task, ""),
            task_op="take",
            task_id=SEGMENT,
            actor="A",
            choices={SEGMENT: dict(action="DANCE", policy="dance")},
        )
        sync.ensure(db)
        with pytest.raises(sync.MtbfSyncError, match="研发同步目标"):
            offline.operate(db, CONTEXT, req, "", "")
        assert rec.active
        with pytest.raises(sync.MtbfSyncError, match="lost reply"):
            offline.operate(db, CONTEXT, req, "https://rd.invalid", ACCOUNT)
        assert not rec.list()["offline_task"]
        assert db.db.execute("SELECT 1 FROM mtbf_taking").fetchone()
        assert not db.db.execute("SELECT 1 FROM mtbf_auto_segments").fetchone()
    with closing(new()) as rec, closing(FactoryStore(tmp_path / "pc")) as db:
        sync.ensure(db)
        receipts = {"bad-uuid": {}, **rec.list()["confirmed"]}
        errors = offline.recover(
            db, receipts, ROBOT, "SN-1", "https://rd.invalid", "https://rd.invalid/other"
        )
        assert len(errors) == 1 and "bad-uuid" in errors[0]
        assert not db.db.execute("SELECT 1 FROM mtbf_taking").fetchone()
        assert db.db.execute("SELECT owner FROM mtbf_auto_segments").fetchone()[0] == flow.owner(
            ACCOUNT
        )
        assert flow.history(db, SEGMENT, flow.owner(ACCOUNT))[0]["data"]["policy"] == "dance"


def test_continuous_frames_resume_after_abandoned_prepare(setup):
    new, _ = setup
    with closing(new()) as rec:
        rec.start_task(identity(SEGMENT))
        task = rec.list()["offline_task"]
        rec.task_op(SEGMENT, cmd(task, "prepare"))
        stamp = [time.monotonic()]
        rec.policy_frame = lambda: stamp[0]
        for _ in range(5):
            stamp[0] = time.monotonic()
            rec.capture()
        assert not rec.active
        rec._resume_deadline = time.monotonic() - 1
        for _ in range(4):
            stamp[0] = time.monotonic()
            rec.capture()
        assert rec.active and rec.active["segment_id"] != SEGMENT


def test_bundle_real_routes_and_compact_directory(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from rp1_robot.mtbf_api import register_mtbf_routes

    new, _ = setup
    with closing(new()) as rec:
        app = FastAPI()
        register_mtbf_routes(app, rec, rec.journal)
        with TestClient(app) as client:
            url = "/api/v1/mtbf/"
            assert client.post(url + "sessions", json=identity(SEGMENT)).status_code == 200
            rows = client.get(url + "runs").json()
            assert rows["offline_task"] and rows["offline_version"] == 1
            assert (
                client.post(
                    url + "sessions/" + SEGMENT, json=cmd(rows["offline_task"], "prepare")
                ).status_code
                == 200
            )
            row = rec.list()["segments"][0]
            large = [dict(row, segment_id=str(uuid4()), metrics="x" * 8000) for _ in range(450)]
            monkeypatch.setattr(
                rec, "list", lambda: dict(segments=large, confirmed={}, active_segment_id=None)
            )
            page = client.get(url + "runs").json()
            assert len(page["segments"]) == page["next_offset"] == 96
            assert "metrics" not in page["segments"][0]
            assert client.get(url + "runs?offset=96").json()["snapshot"] == page["snapshot"]
