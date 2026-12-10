"""Synthetic evidence only: the current policy is not a hardware verdict."""

import copy
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from rp1_monitor import factory_result_summary, factory_store
from rp1_monitor.desktop_factory import FactoryPanel
from rp1_monitor.factory_codec import encode_payload
from rp1_monitor.factory_duration_policy import duration_requirement, duration_status
from rp1_monitor.factory_store import FactoryStore


@pytest.mark.parametrize("duration,met", [(7199.9, False), (7200, True), (7200.1, True), (None, False)])
def test_standing_has_inclusive_two_hour_minimum(duration, met):
    result = duration_requirement("standing", duration)
    assert result == {"duration_required": True, "minimum_test_seconds": 7200, "duration_satisfied": met}


@pytest.mark.parametrize("kind", ["walking", "running", "stunt"])
@pytest.mark.parametrize("duration", [0, 1, 7199, None])
def test_other_motion_has_no_two_hour_requirement(kind, duration):
    result = duration_requirement(kind, duration)
    assert result == {"duration_required": False, "minimum_test_seconds": None, "duration_satisfied": None}
    assert duration_status({**result, "duration_seconds": duration}) == "无两小时时长要求"


def test_segment_interpretation_preserves_robot_original_summary(tmp_path, monkeypatch):
    store = FactoryStore(tmp_path / "pc")
    db_path = tmp_path / "evidence.sqlite"
    original = {"schema_version": "rp1.factory.key-data.v1", "duration_seconds": 7200,
                "minimum_test_seconds": 7200, "duration_satisfied": False, "metrics": {}}
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE metadata (key TEXT, value BLOB)")
        db.execute("CREATE TABLE samples (elapsed_seconds REAL)")
        db.executemany("INSERT INTO metadata VALUES(?, ?)", [
            ("recording_duration_seconds", json.dumps(7200)),
            ("key_data_summary", encode_payload(original)),
        ])
    before = db_path.read_bytes()
    monkeypatch.setattr(store, "_segment", lambda _: {"segment_id": str(uuid4()), "test_type": "standing"})

    @contextmanager
    def evidence(_):
        with sqlite3.connect(db_path) as db:
            yield db

    monkeypatch.setattr(factory_store, "_open_evidence", evidence)
    summary = store.segment_summary(str(uuid4()))
    assert summary["duration_satisfied"] is True
    assert summary["source_duration_satisfied"] is False
    assert summary["duration_seconds"] == 7200
    assert db_path.read_bytes() == before
    store.close()


def test_legacy_group_uses_latest_standing_and_retains_short_attempts(tmp_path, monkeypatch):
    store = FactoryStore(tmp_path / "pc")
    records = [
        {"test_type": "standing", "started_at": "2026-11-11T01:00:00+00:00", "segment_id": "a", "state": "sealed"},
        {"test_type": "walking", "started_at": "2026-11-11T02:00:00+00:00", "segment_id": "b", "state": "sealed"},
        {"test_type": "standing", "started_at": "2026-11-11T03:00:00+00:00", "segment_id": "c", "state": "sealed"},
        {"test_type": "running", "started_at": "2026-11-11T04:00:00+00:00", "segment_id": "d", "state": "sealed"},
    ]
    monkeypatch.setattr(store, "list_segments", lambda _: records)
    monkeypatch.setattr(store, "segment_summary", lambda key: {"duration_satisfied": key == "c"})
    assert store.item_duration_satisfied("SN", 4)
    records[2]["state"] = "interrupted"
    assert not store.item_duration_satisfied("SN", 4)
    assert store.item_duration_satisfied("SN", 5)
    assert len(records) == 4
    store.close()


def test_prior_manual_result_survives_rule_change_only_with_same_evidence(tmp_path, monkeypatch):
    new_rules = copy.deepcopy(factory_result_summary._rules())
    old_rules = copy.deepcopy(new_rules)
    for row in old_rules["rows"]:
        key = row["case_code"] + ("/" + row["source_id"] if row["level"] == "子项" else "")
        if key in factory_result_summary._LEGACY_MOTION_RULES:
            row["criterion"], row["criterion_source"] = factory_result_summary._LEGACY_MOTION_RULES[key]
    monkeypatch.setattr(factory_result_summary, "_rules", lambda: old_rules)
    store = FactoryStore(tmp_path / "pc")
    row = next(x for x in store.report_rows("SN") if x["row_key"] == "SYS-010/walking")
    store.save_report_edits("SN", [{"row_key": row["row_key"], "source_token": row["source_token"],
                                    "fields": {"verdict": "通过", "notes": "现场人工观察"}}])
    monkeypatch.setattr(factory_result_summary, "_rules", lambda: new_rules)
    migrated = next(x for x in store.report_rows("SN") if x["row_key"] == row["row_key"])
    assert migrated["verdict"] == "通过" and migrated["notes"] == "现场人工观察"
    assert "无两小时时长要求" in migrated["criterion"]
    store.set_model_dof("SN", 28)
    changed = next(x for x in store.report_rows("SN") if x["row_key"] == row["row_key"])
    assert changed["verdict"] != "通过"
    store.close()


def test_new_standing_pass_requires_verifiable_segment_but_other_actions_do_not(tmp_path, monkeypatch):
    store = FactoryStore(tmp_path / "pc")
    rows = {row["row_key"]: row for row in store.report_rows("SN")}

    def edit(key, verdict):
        return {"row_key": key, "source_token": rows[key]["source_token"], "fields": {"verdict": verdict}}

    with pytest.raises(ValueError, match="站立尚无已正常结束"):
        store.save_report_edits("SN", [edit("SYS-009", "通过")])
    for key in ("SYS-010/walking", "SYS-010/running", "SYS-011"):
        rows = {row["row_key"]: row for row in store.report_rows("SN")}
        store.save_report_edits("SN", [edit(key, "通过")])
    rows = {row["row_key"]: row for row in store.report_rows("SN")}
    assert all(rows[key]["verdict"] == "通过" for key in ("SYS-010/walking", "SYS-010/running", "SYS-011"))
    assert all(rows[key]["source_kind"] == "human" for key in ("SYS-010/walking", "SYS-010/running", "SYS-011"))
    monkeypatch.setattr(factory_result_summary, "standing_review_context", lambda _, sn, **kwargs: {
        "state": "sealed", "duration_seconds": 7200, "duration_satisfied": True,
    })
    store.save_report_edits("SN", [edit("SYS-009", "通过")])
    assert next(row for row in store.report_rows("SN") if row["row_key"] == "SYS-009")["verdict"] == "通过"
    store.close()


def test_short_standing_and_walking_can_be_frozen_with_running_unmeasured(tmp_path):
    from contextlib import closing

    from test_motion_report_template import imported

    from rp1_monitor.factory_bridge import BridgeError, require_final_factory_results
    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_trace_upload import select_project_rows

    with closing(FactoryStore(tmp_path / "local")) as store:
        sn = "SIM-REPORT"
        imported(store, tmp_path, "standing", summary=True, axis_count=24)
        imported(store, tmp_path, "walking", summary=True, axis_count=24)
        parent = next(row for row in store.report_rows(sn) if row["row_key"] == "SYS-010")
        store.save_report_edits(sn, [dict(row_key="SYS-010", source_token=parent["source_token"],
                                          fields={"verdict": "通过"})], station_id="SYN-TEST")
        directory = tmp_path / "exports"
        preview = preview_result_csv(store.export_result_summary(sn, directory))
        rows = [row for row in preview["rows"] if row["case_code"] in {"SYS-009", "SYS-010"}]
        by_name = {r["test_name"]: r["record_id"] for r in rows}
        reviews = {by_name["站立"]: "通过", by_name["行走"]: "通过", parent["record_id"]: "待复核"}
        assert "尚未全部完成" in factory_result_summary.submission_verdict_blocker(
            rows, {key: verdict for key, verdict in reviews.items() if key != parent["record_id"]}
        )
        assert not factory_result_summary.submission_verdict_blocker(rows, reviews)

        def export(audit):
            return Path(store.export_result_summary(
                sn, directory, expected_sha256=preview["sha256"], reviews=reviews,
                reviewer="林明", standing_review=audit,
            ))

        with pytest.raises(factory_result_summary.ReportReviewRequired, match="复核理由"):
            export(None)
        assert next(row for row in store.report_rows(sn) if row["row_key"] == "SYS-010")["verdict"] == "通过"
        path = export({"reviewer": "林明", "reason": "隔离验证短时证据的人工复核"})
        raw = select_project_rows(path.read_bytes(), ["SYS-009", "SYS-010"])
        require_final_factory_results(raw)
        final = {row["row_key"]: row for row in store.report_rows(sn)}
        assert final["SYS-009"]["verdict"] == final["SYS-010/walking"]["verdict"] == "通过"
        assert final["SYS-010/running"]["verdict"] == "未测试"
        assert final["SYS-010"]["verdict"] == "待复核"
        assert "实际采集时长 10" in final["SYS-009"]["notes"]
        assert "复核人 林明" in final["SYS-009"]["notes"]
        assert "复核理由 隔离验证短时证据的人工复核" in final["SYS-009"]["notes"]
        trace = json.loads(Path(str(path) + ".trace.json").read_text())
        edits = [change for change in trace["edit_history"] if change["row_key"] == "SYS-010"]
        assert edits[-1]["before"]["verdict"] == "通过" and edits[-1]["after"]["verdict"] == "待复核"
        with pytest.raises(BridgeError, match="factory_final_verdict_required"):
            require_final_factory_results(raw.replace(",通过,".encode(), ",待复核,".encode()))


def test_explicit_absent_running_strategy_is_final_and_new_running_evidence_reopens_review(tmp_path):
    from contextlib import closing

    from test_motion_report_template import imported

    from rp1_monitor.factory_bridge import (
        RUNNING_NOT_APPLICABLE_NOTE,
        BridgeError,
        require_final_factory_results,
    )
    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_trace_upload import select_project_rows

    with closing(FactoryStore(tmp_path / "local")) as store:
        sn = "SIM-REPORT"
        imported(store, tmp_path, "walking", axis_count=24)
        store.save_report_edits("", [], "SYN-PC")
        directory = tmp_path / "exports"
        preview = preview_result_csv(store.export_result_summary(sn, directory))
        rows = [row for row in preview["rows"] if row["case_code"] == "SYS-010"]
        key = {r["original_check_id"]: r["record_id"] for r in rows}
        reviews = {key["walking"]: "通过", key["running"]: "不适用"}
        revision = factory_result_summary.project_factory_reviews(rows, reviews)
        assert [r["verdict"] for r in revision if r["level"] == "项目"] == ["通过"]
        assert not factory_result_summary.submission_verdict_blocker(rows, reviews)
        assert "待复核" in factory_result_summary.submission_verdict_blocker(rows, {key["running"]: "不适用"})
        path = Path(store.export_result_summary(
            sn, directory, expected_sha256=preview["sha256"], reviews=reviews, reviewer="林明",
        ))
        raw = select_project_rows(path.read_bytes(), ["SYS-010"])
        require_final_factory_results(raw)
        with pytest.raises(BridgeError, match="factory_final_verdict_required"):
            require_final_factory_results(raw.replace(RUNNING_NOT_APPLICABLE_NOTE.encode(), b""))
        final = {row["row_key"]: row for row in store.report_rows(sn)}
        assert final["SYS-010"]["verdict"] == final["SYS-010/walking"]["verdict"] == "通过"
        assert final["SYS-010/running"]["verdict"] == "不适用"
        assert RUNNING_NOT_APPLICABLE_NOTE in final["SYS-010/running"]["notes"]
        audit = json.loads(Path(str(path) + ".trace.json").read_text())
        assert any(h["row_key"] == "SYS-010/running" and h["before"]["verdict"] == "未测试"
                   and h["after"]["verdict"] == "不适用" for h in audit["edit_history"])

        imported(store, tmp_path, "running", start_offset=60, axis_count=24)
        running = next(row for row in store.report_rows(sn) if row["row_key"] == "SYS-010/running")
        assert running["verdict"] == "待复核" and RUNNING_NOT_APPLICABLE_NOTE not in running["notes"]
        with pytest.raises(ValueError, match="已有跑步记录或结论"):
            store.save_report_edits(sn, [dict(row_key=running["row_key"], source_token=running["source_token"],
                                              fields={"verdict": "不适用"})])


def test_28_axis_stunt_remains_not_applicable(tmp_path):
    store = FactoryStore(tmp_path / "pc")
    store.set_model_dof("SN", 28)
    row = next(row for row in store.report_rows("SN") if row["row_key"] == "SYS-011")
    assert row["verdict"] == "不适用"
    with pytest.raises(ValueError, match="28轴"):
        store.save_report_edits("SN", [{"row_key": "SYS-011", "source_token": row["source_token"],
                                        "fields": {"verdict": "通过"}}])
    store.close()


def test_factory_screen_displays_current_requirements(tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: None, directory=tmp_path / "pc")
    panel.workbench.select_case("SYS-009")
    panel.update_duration()
    assert any(value in panel.motion_duration_caption.text() for value in ("2小时", "02:00:00"))
    panel.workbench.select_case("SYS-011")
    panel.update_duration()
    assert "无两小时时长要求" in panel.motion_duration_caption.text()
    assert "超过2小时" not in panel.manual_deploy_guide.text()
    panel.shutdown()
    panel.close()
    app.processEvents()


def test_short_stunt_manual_result_not_rejected_for_duration():
    row = {"actual_result": "", "evidence": "", "verdict": "未测试", "_inputs": []}
    segment = {"segment_id": "segment", "state": "sealed", "source_kind": "simulated",
               "started_at": "2026-11-11T00:00:00Z", "ended_at": "2026-11-11T00:01:00Z"}
    summaries = {"segment": {"duration_seconds": 60, "key_data_summary": {}, "error": ""}}
    conclusion = {"segment_ids": ["segment"], "status": "pass"}

    class Store:
        packages = Path("/tmp/simulated")

    factory_result_summary._motion_row(Store(), row, [segment], summaries, conclusion, stunt=True)
    assert row["verdict"] == "通过"  # This comes from the recorded human conclusion.
