"""Synthetic SQLite, real backup manifests and read-only transports. Never contact a robot."""

import base64
import csv
import io
import json
import os
import shutil
import zipfile
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from test_motion_report_template import imported

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor import motion_history as history
from rp1_monitor.factory_bridge import BridgeError
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_client import MotionReader

SN = "SIM-REPORT"
RID = "SIM-PRINT"
CID = SN + "#1"
IDENTITY = (RID, "ros2")
BASE = evidence.base(SN, 1)


def record(store, folder, kind="standing", offset=0, **kwargs):
    store.set_model_dof(SN, 24)
    result = imported(
        store,
        folder,
        kind,
        source_kind="ros2",
        summary=True,
        axis_count=24,
        start_offset=offset,
        **kwargs,
    )
    return history.clean(store._segment(result["segment_id"]))


class Platform:
    system = "MFG"
    base_url = "https://site.invalid"

    def __init__(self, source, folder):
        ledger.ensure(source)
        manifest, blocks = evidence.prepare(source, SN, CID, folder)
        assert manifest["missing"] == []
        self.index = dict(manifest=manifest, fingerprint=evidence.digest(evidence.encode(manifest)))
        self.remote = dict(
            sn=SN,
            identity=dict(robot_id=RID),
            cycle=dict(cycle_id=CID, state="OPEN"),
            model="24轴",
            backup_contract=1,
        )
        self.files = {f["sha256"]: f for f in manifest["files"]}
        self.blocks = {
            k: path.read_bytes()[offset : offset + evidence.BLOCK]
            for k, (path, offset) in blocks.items()
        }
        self.calls = []
        self.fail = None

    def call(self, method, path):
        assert method == "GET"
        self.calls.append(path)
        if self.fail:
            raise self.fail
        if path == ledger.BASE + SN + "?summaries=false":
            return self.remote
        if path == BASE:
            return dict(items=[self.index, self.index])
        assert path.startswith(BASE + "/files/")
        sha, index = path.split("/")[-2:]
        f = self.files[sha]
        assert f["kind"] in {"facts", "segment"}
        return {"data": base64.b64encode(self.blocks[f["parts"][int(index)]])}

    def check_cancel(self):
        pass

    def clear(self):
        pass

    def cancel_current_request(self):
        pass

    def motion_reader(self, generation, cancelled):
        return self


class Robot:
    robot_id, source_kind = IDENTITY

    def __init__(self, source, rows):
        self.source = source
        self.rows = {r["segment_id"]: r for r in rows}

    def list_segments(self):
        return {
            "segments": [
                {k: v for k, v in m.items() if k not in ("bytes", "sha256", "data_file")}
                for m in self.rows.values()
            ]
        }

    def manifest(self, uid):
        return self.rows[uid]

    def stage_segment(self, uid, tmp, expected_info):
        assert self.manifest(uid) == expected_info
        original = self.source.packages / uid
        paths = [Path(tmp) / f for f in ("manifest.json", "segment.sqlite")]
        for f in paths:
            shutil.copyfile(original / f.name, f)
        return paths


@pytest.fixture
def desks(tmp_path):
    with (
        closing(FactoryStore(tmp_path / "desktop")) as desk,
        closing(FactoryStore(tmp_path / "old")) as prior,
    ):
        desk.set_model_dof(SN, 24)
        yield desk, prior


def copy_local(desk, old, row):
    folder = old.packages / row["segment_id"]
    desk.import_segment(folder / "manifest.json", folder / "segment.sqlite")


def test_two_standing_robot_empty_four_backed_up(desks, tmp_path):
    desk, prior = desks
    one = record(prior, tmp_path, count=7227)
    two = record(prior, tmp_path, offset=9000, count=3610)
    record(prior, tmp_path, "walking")
    record(prior, tmp_path, "stunt")
    for r in (one, two):
        copy_local(desk, prior, r)
    platform = Platform(prior, tmp_path)
    args = dict(client=platform, robot=Robot(prior, []), target=IDENTITY)
    index = history.refresh(desk, SN, **args)
    assert not index.issues, index.issues
    assert len(index.items) == index.platform_count == 4
    assert [s.duration for s in index.visible("standing")] == [3614, 7231]
    assert all(s.copies == {"local", "platform"} for s in index.visible("standing"))
    assert len(desk.list_segments(SN)) == 2
    assert not any(r["sha256"] in url for url in platform.calls for r in (one, two))
    synced = history.refresh(desk, SN, sync=True, **args)
    assert synced.restored == {"robot": 0, "platform": 2} and synced.before == 2
    assert not synced.failed and len(desk.list_segments(SN)) == 4
    assert ledger.local_events(desk, SN, CID) == []
    assert not desk.db.execute("SELECT 1 FROM report_edits").fetchone()
    repeated = history.refresh(desk, SN, sync=True, **args)
    assert not repeated.failed and not any(repeated.restored.values())
    assert len(repeated.visible("walking")) == len(repeated.visible("stunt")) == 1
    assert not repeated.visible("running")


def test_per_segment_import_dedup_conflict_and_export(desks, tmp_path):
    desk, prior = desks
    walk = record(prior, tmp_path, "walking")
    run = record(prior, tmp_path, "running")
    robot = Robot(prior, [run, walk])
    api = Platform(prior, tmp_path)
    args = dict(client=api, robot=robot, target=IDENTITY, sync=True)
    for item, origin in ((walk, "platform"), (run, "robot")):
        result = history.refresh(
            desk, SN, selected=(item["segment_id"], item["sha256"], origin), **args
        )
        assert not result.failed and result.restored[origin] == 1
        assert result.visible(item["test_type"])[0].copies == {"local", "platform", "robot"}
    path = history.export_segment(desk, walk, tmp_path / "run.zip")
    with zipfile.ZipFile(path) as archive:
        assert json.loads(archive.read("manifest.json")) == walk
        assert evidence.digest(archive.read("segment.sqlite")) == walk["sha256"]
        assert (
            len(list(csv.reader(io.StringIO(archive.read("samples.csv").decode("utf-8-sig"))))) == 7
        )
    with pytest.raises(FileExistsError):
        history.export_segment(desk, walk, path)
    robot.rows[run["segment_id"]] = dict(run, sha256="a" * 64)
    conflict = history.refresh(desk, SN, **args)
    assert len(conflict.failed) == 1 and conflict.conflicts()[0].uid == run["segment_id"]
    assert history.local_file(desk, run).is_file()


@pytest.mark.parametrize(
    "status,expected", [(401, "未登录"), (403, "无权限"), (404, "接口不支持"), (503, "网络异常")]
)
def test_platform_unavailable_keeps_pc_records(desks, tmp_path, status, expected):
    desk, prior = desks
    item = record(prior, tmp_path)
    copy_local(desk, prior, item)
    api = Platform(prior, tmp_path)
    api.fail = BridgeError("unavailable", status)
    result = history.refresh(desk, SN, client=api, sync=True)
    assert result.before == 1 and result.platform_count is None
    assert expected in result.issues["platform"] and "未连接" in result.issues["robot"]
    assert result.visible("standing")[0].local


@pytest.mark.parametrize(
    "bad",
    ["checksum", "cycle", "robot", "sn", "simulated", "manifest", "domain", "changed", "site"],
)
def test_foreign_or_corrupt_platform_never_imported(desks, tmp_path, bad):
    desk, prior = desks
    item = record(prior, tmp_path)
    api = Platform(prior, tmp_path)
    if bad == "checksum":
        api.blocks[api.files[item["sha256"]]["parts"][0]] = b"damaged"
    elif bad == "cycle":
        api.remote["cycle"]["cycle_id"] = SN + "#2"
    elif bad == "robot":
        api.remote["identity"]["robot_id"] = "other"
    elif bad == "sn":
        api.remote["sn"] = "other"
    elif bad == "simulated":
        api.index["manifest"]["source_kind"] = "simulated"
        api.index["fingerprint"] = evidence.digest(evidence.encode(api.index["manifest"]))
    elif bad == "manifest":
        api.index["fingerprint"] = "b" * 64
    elif bad == "domain":
        desk.set_sn_domain(SN, "RD", "testing")
    elif bad == "changed":
        api.check_cancel = lambda: (_ for _ in ()).throw(BridgeError("cancelled"))
    else:
        with desk.db:
            desk.db.execute(
                "INSERT INTO ledger_meta VALUES(?,?)", ("site:" + SN, "https://other.invalid")
            )
    result = history.refresh(desk, SN, client=api, sync=True)
    assert "platform" in result.issues or result.failed
    assert not desk.list_segments(SN)
    if bad in ("domain", "site"):
        assert not api.calls


def test_simulated_isolation_and_no_summary_as_samples(desks, tmp_path):
    desk, prior = desks
    entry = record(prior, tmp_path)
    sim = imported(desk, tmp_path, "standing", axis_count=24)
    result = history.refresh(
        desk,
        SN,
        robot=Robot(prior, [entry]),
        target=IDENTITY,
        client=Platform(prior, tmp_path),
        sync=True,
    )
    assert "机器人身份" in result.issues["robot"] and "机器人身份" in result.issues["platform"]
    assert list(result.items) == [sim["segment_id"]]
    with closing(FactoryStore(tmp_path / "empty")) as empty:
        empty.set_model_dof(SN, 24)
        assert not history.refresh(empty, SN).items


def test_short_standing_review_is_linked_not_automatic(desks, tmp_path):
    desk, _ = desks
    m = record(desk, tmp_path)

    def current():
        return next(r for r in desk.report_rows(SN) if r["row_key"] == "SYS-009")

    row = current()
    desk.save_report_edits(
        SN,
        [
            dict(
                row_key="SYS-009",
                source_token=row["source_token"],
                fields={"verdict": "通过"},
                standing_review=dict(reviewer="李四", reason="隔离复核记录"),
            )
        ],
    )
    result = history.standing_evidence(desk, SN, current(), history.local_index(desk, SN))
    assert result["reviewer"] == "李四" and result["reason"] == "隔离复核记录"
    assert result["linked"][0].duration < 7200 and result["verdict"] == "通过"
    record(desk, tmp_path, offset=8000)
    after = history.standing_evidence(desk, SN, current(), history.local_index(desk, SN))
    assert not after["reviewer"] and after["verdict"] == "待复核"
    original = desk.packages / m["segment_id"] / "segment.sqlite"
    original.chmod(0o600)
    original.write_bytes(b"damaged")
    assert not history.local_index(desk, SN).items[m["segment_id"]].local


def test_history_has_no_upload_path():
    reader = MotionReader("https://site.invalid", system="MFG")
    for method, path in [("POST", BASE), ("GET", "/api/v1/whole-machine/presence/"), ("PUT", BASE)]:
        with pytest.raises(BridgeError, match="forbidden"):
            reader.call(method, path)


def test_desktop_history_offline_actions_and_session_switch(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QFileDialog
    from test_factory_motion_workflow import wait_for

    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "", directory=tmp_path / "gui")
    panel.resize(1440, 950)
    ui = panel.motion_history
    desk = panel.store

    def idle():
        return not panel.busy and not panel.result_summary.busy and ui.task is None

    def shot(name):
        if out := os.environ.get("RP1_MOTION_TEST_SCREEN"):
            app.processEvents()
            panel.grab().save(str(Path(out) / name))

    try:
        with closing(FactoryStore(tmp_path / "backup")) as prior:
            first = record(prior, tmp_path, count=7227)
            second = record(prior, tmp_path, offset=9000, count=3610)
            record(prior, tmp_path, "walking")
            record(prior, tmp_path, "running", offset=600)
            record(prior, tmp_path, "stunt")
            platform = Platform(prior, tmp_path)
            desk.set_model_dof(SN, 24)
            for r in (first, second):
                copy_local(desk, prior, r)
        row = next(r for r in desk.report_rows(SN) if r["row_key"] == "SYS-009")
        desk.save_report_edits(
            SN,
            [
                dict(
                    row_key="SYS-009",
                    source_token=row["source_token"],
                    fields={"verdict": "通过"},
                    standing_review=dict(reviewer="李四", reason="隔离验证，人工复核时长记录"),
                )
            ],
        )
        panel.activate_sn(SN)
        panel.workbench.select_case("SYS-009")
        panel.show()
        wait_for(app, idle)
        assert ui.table.rowCount() == 2
        assert "本机已有 2 段" in ui.counts.text()
        assert "平台状态未知" in ui.status.text()
        assert "未连接" in ui.status.text()
        assert (
            "李四" in ui.fields[5].text()
            and "不足" in ui.fields[4].text()
            and "满足" in ui.fields[4].text()
        )
        assert "通过" in ui.fields[0].text()
        assert panel.duration_label.text() == "—"
        shot("offline.png")
        ui.bind(
            platform,
            dict(
                authenticated=True,
                system="MFG",
                generation=1,
                can_submit_factory=True,
                user={"id": "fake"},
            ),
        )
        wait_for(app, idle)
        assert ui.data.platform_count == 5
        assert len(desk.list_segments(SN)) == 2
        assert "平台已备份 2 段" in ui.counts.text()
        shot("standing.png")
        actions = ui.table.cellWidget(0, 9).menu().actions()
        assert [a.isEnabled() for a in actions] == [True, True, True, False, False, True]
        actions[1].trigger()
        wait_for(app, idle)
        assert panel.work_tabs.currentIndex() == 1
        assert panel.plot.listDataItems(), panel.curve_note.text()
        assert panel.key_data_table.rowCount() > 0
        shot("curve.png")
        panel.work_tabs.setCurrentIndex(0)
        actions = ui.table.cellWidget(0, 9).menu().actions()
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *a: (str(tmp_path / "ui.zip"), "")
        )
        actions[5].trigger()
        wait_for(app, idle)
        assert (tmp_path / "ui.zip").is_file()
        panel.workbench.select_case("SYS-010")
        wait_for(app, idle)
        assert ui.table.rowCount() == 1 and ui.table.item(0, 1).text() == "行走"
        assert not ui.result.isVisible()
        panel.test_type.setCurrentIndex(panel.test_type.findData("running"))
        wait_for(app, idle)
        assert ui.table.rowCount() == 1 and ui.table.item(0, 1).text() == "跑步"
        assert ui.table.cellWidget(0, 9).menu().actions()[4].isEnabled()
        ui.sync.click()
        wait_for(app, idle)
        assert len(desk.list_segments(SN)) == 5 and "从平台恢复 3 段" in ui.status.text()
        panel.workbench.select_case("SYS-011")
        wait_for(app, idle)
        assert ui.table.rowCount() == 1 and ui.table.item(0, 1).text() == "UFO特技"
        ui.bind(platform, dict(authenticated=False, generation=2))
        wait_for(app, idle)
        assert "未登录" in ui.status.text()
        assert ui.table.rowCount() == 1 and ui.table.item(0, 5).text() == "有"
        desk.set_model_dof("OTHER", 24)
        panel.activate_sn("OTHER")
        wait_for(app, idle)
        assert not ui.rows and ui.table.rowCount() == 0
    finally:
        wait_for(app, panel.shutdown)
        panel.close()
        panel.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("name", ["manifest.json", "segment.sqlite", "folder", "damaged"])
def test_missing_files_can_be_repaired_without_replacing_any_original(desks, tmp_path, name):
    desk, prior = desks
    m = record(prior, tmp_path)
    uid = m["segment_id"]
    copy_local(desk, prior, m)
    when = desk._segment(uid)["imported_at"]
    root = desk.packages / uid
    to_keep = None
    if name == "folder":
        root.rename(tmp_path / "moved")
    elif name == "damaged":
        path = root / "segment.sqlite"
        path.chmod(0o600)
        path.write_bytes(b"do not overwrite")
    else:
        to_keep = root / ("segment.sqlite" if name == "manifest.json" else "manifest.json")
        ino = to_keep.stat().st_ino
        (root / name).rename(tmp_path / "moved")
    result = history.refresh(desk, SN, client=Platform(prior, tmp_path), sync=True)
    assert result.before == 0 and desk._segment(uid)["imported_at"] == when
    if name == "damaged":
        assert result.failed and not result.items[uid].local
        assert path.read_bytes() == b"do not overwrite"
    else:
        assert result.items[uid].local and not result.failed, result.failed
        assert history.local_file(desk, m).is_file() and result.restored["platform"] == 1
        if to_keep:
            assert to_keep.stat().st_ino == ino


def test_network_cache_never_restores_or_crosses_session_or_sample(desks, tmp_path):
    desk, prior = desks
    m = record(prior, tmp_path)
    api = Platform(prior, tmp_path)
    last = history.refresh(desk, SN, client=api)
    api.fail = BridgeError("network_error")
    result = history.refresh(desk, SN, client=api, previous=last, sync=True)
    assert result.items[m["segment_id"]].copies == set()
    assert result.stale == {m["segment_id"]} and result.failed
    assert result.platform_count is None and not desk.list_segments(SN)
    api.generation = 2
    assert not history.refresh(desk, SN, client=api, previous=last).items
    del api.generation
    api.fail = BridgeError("forbidden", 403)
    assert not history.refresh(desk, SN, client=api, previous=last).items


def test_restore_rechecks_robot_after_platform_download(desks, tmp_path):
    desk, prior = desks
    m = record(prior, tmp_path)
    api = Platform(prior, tmp_path)
    call = api.call

    def change(method, path):
        data = call(method, path)
        if m["sha256"] in path:
            api.remote["identity"]["robot_id"] = "other"
        return data

    api.call = change
    result = history.refresh(desk, SN, client=api, sync=True)
    assert result.failed and "身份" in result.failed[0] and not desk.list_segments(SN)


def test_reader_failure_cannot_hide_verified_local_record(desks, tmp_path):
    desk, _ = desks
    m = record(desk, tmp_path)
    stages = []

    def denied():
        assert stages == [True]
        raise BridgeError("forbidden", 403)

    result = history.refresh(
        desk, SN, get_reader=denied, show=lambda h: stages.append(h.items[m["segment_id"]].local)
    )
    assert result.items[m["segment_id"]].local and "无权限" in result.issues["platform"]


def test_reader_independent_of_upload_job_and_session(tmp_path):
    from rp1_monitor.platform_client import PlatformSessionClient
    from rp1_monitor.platform_workspace import NativePlatformService

    service = NativePlatformService(tmp_path / "service", factory_directory=tmp_path / "factory")
    live = PlatformSessionClient("https://site.invalid", system="MFG")
    service.client = live
    live.user = dict(id="fixture", mfg_roles=["MFG_OPERATOR"])
    try:
        with service._lock:  # another authorised ledger upload is in progress
            reader = service.motion_reader(live.generation, Event())
            assert reader is not live and reader.cookies is not live.cookies
        assert service._lock.acquire(blocking=False)
        service._lock.release()
        reader.cancel_current_request()
        live.check_cancel()
        live.clear()
        with pytest.raises(BridgeError):
            reader.check_cancel()
    finally:
        service.close()


def test_robot_history_review_links_only_exact_verified_originals(desks, tmp_path):
    from rp1_monitor import robot_result_sync as robot

    desk, prior = desks
    first = record(prior, tmp_path, count=7211)
    last = record(prior, tmp_path, count=3601, offset=9000)
    row = next(r for r in prior.report_rows(SN) if r["row_key"] == "SYS-009")
    prior.save_report_edits(
        SN,
        [
            dict(
                row_key="SYS-009",
                source_token=row["source_token"],
                fields={"verdict": "通过"},
                standing_review=dict(reviewer="李四", reason="现场人工复核"),
            )
        ],
    )
    remote = next(r for r in robot._entries(prior, SN, RID) if r["row_key"] == "SYS-009")
    with desk.db:
        desk.db.execute(
            "INSERT INTO robot_sample_binding(sample_id,robot_id) VALUES(?,?)", (SN, RID)
        )
        robot._remember(desk, SN, {"SYS-009": remote})

    def latest():
        row = next(r for r in desk.report_rows(SN) if r["row_key"] == "SYS-009")
        return history.standing_evidence(desk, SN, row, history.local_index(desk, SN))

    only = latest()
    assert only["verdict"] == "通过" and not only["linked"]
    assert "机器人" in only["origin"] and only["reviewer"] == "李四"
    api = Platform(prior, tmp_path)
    restored = history.refresh(desk, SN, client=api, sync=True)
    assert not restored.failed
    actual = latest()
    assert actual["verdict"] == "通过" and actual["reason"] == "现场人工复核"
    assert actual["reviewer"] == "李四" and "机器人" in actual["origin"]
    assert [s.uid for s in actual["linked"]] == [last["segment_id"], first["segment_id"]]


def test_slow_old_sn_never_delays_new_local_index_or_emits_stale_results(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from test_factory_motion_workflow import wait_for

    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    entered, release = Event(), Event()
    panel = FactoryPanel(lambda: "", directory=tmp_path / "ui")
    ui = panel.motion_history
    desk = panel.store
    try:
        m = record(desk, tmp_path)
        server = Platform(desk, tmp_path)
        get = server.call

        def slow(method, path):
            if "OTHER" in path:
                entered.set()
                assert release.wait(20)
                raise BridgeError("denied", 403)
            return get(method, path)

        server.call = slow
        desk.set_model_dof("OTHER", 24)
        panel.activate_sn("OTHER")
        panel.workbench.select_case("SYS-009")
        panel.show()
        ui.bind(
            server,
            dict(
                authenticated=True,
                system="MFG",
                generation=2,
                can_submit_factory=True,
                user={"id": "a"},
            ),
        )
        wait_for(app, entered.is_set)
        panel.activate_sn(SN)
        panel.workbench.select_case("SYS-009")
        wait_for(app, lambda: bool(ui.rows) and ui.task is None)
        assert ui.retiring and ui.rows[0].uid == m["segment_id"]
        assert ui.data.sn == SN and "无权限" not in ui.status.text()
        release.set()
        wait_for(app, lambda: not ui.retiring)
        assert ui.rows[0].uid == m["segment_id"] and ui.rows[0].local
        assert ui.data.sn == SN and "无权限" not in ui.status.text()
    finally:
        release.set()
        wait_for(app, panel.shutdown)
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_local_index_recovers_interrupted_publication_but_never_overwrites(desks, tmp_path):
    desk, prior = desks
    m = record(prior, tmp_path)
    key = m["segment_id"]
    made = desk.packages / key
    shutil.copytree(prior.packages / key, made)
    original = made / "segment.sqlite"
    inode = original.stat().st_ino
    assert not desk.list_segments(SN)
    result = history.refresh(desk, SN)
    assert result.reindexed == 1 and result.items[key].local
    assert len(desk.list_segments(SN)) == 1
    assert not history.refresh(desk, SN).reindexed and original.stat().st_ino == inode
    assert not history.refresh(desk, "OTHER").items
    extra = record(prior, tmp_path, offset=300)
    folder = desk.packages / extra["segment_id"]
    shutil.copytree(prior.packages / extra["segment_id"], folder)
    bad = folder / "segment.sqlite"
    bad.write_bytes(b"truncated")
    again = history.refresh(desk, SN, sync=True)
    assert "local" in again.issues and again.items[key].local
    assert (
        not again.reindexed
        and len(desk.list_segments(SN)) == 1
        and bad.read_bytes() == b"truncated"
    )


def test_unindexed_packages_of_ambiguous_identity_are_never_bound(desks, tmp_path):
    desk, prior = desks
    m = record(prior, tmp_path)
    with closing(FactoryStore(tmp_path / "sim")) as sim:
        second = imported(sim, tmp_path, "standing", summary=True)
        for src, item in [(prior, m), (sim, second)]:
            uid = item["segment_id"]
            shutil.copytree(src.packages / uid, desk.packages / uid)
    checked = history.refresh(desk, SN)
    assert not checked.items and "不同机器人或数据来源" in checked.issues["local"]
    assert not desk.list_segments(SN)


def test_platform_restore_does_not_silence_later_measurements(desks, tmp_path):
    from rp1_monitor.robot_result_sync import _entries

    desk, prior = desks
    for kind in ("standing", "walking", "running", "stunt"):
        record(prior, tmp_path, kind)
    result = history.refresh(desk, SN, client=Platform(prior, tmp_path), sync=True)
    assert result.restored["platform"] == 4
    assert not _entries(desk, SN, RID)
    for kind in ("standing", "walking", "running", "stunt"):
        record(desk, tmp_path, kind, offset=100)
    fresh = _entries(desk, SN, RID)
    assert {e["row_key"] for e in fresh} == {
        "SYS-009",
        "SYS-010",
        "SYS-010/walking",
        "SYS-010/running",
        "SYS-011",
    }
