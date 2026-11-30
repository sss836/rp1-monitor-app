"""Exercise the print and evidence paths on synthetic, imported recording files."""

import hashlib
import json
import sqlite3
import tarfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from rp1_monitor.factory_codec import encode_payload
from rp1_monitor.factory_evidence_bundle import build_bundle
from rp1_monitor.factory_models import FactorySegmentInfo
from rp1_monitor.factory_motion_report import TREND_BUCKETS, motion_report
from rp1_monitor.factory_result_summary import _json
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.factory_test_report import export_test_report
from rp1_monitor.factory_trace_upload import select_project_rows, select_trace_projects


def imported(store, tmp_path, kind, *, summary=False, count=6, full_axes=False):
    uid = str(uuid4())
    source = tmp_path / uid
    source.mkdir()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sn, robot = "SIM-REPORT", "SIM-PRINT"
    rows = []
    quantities = {"position": "rad", "velocity": "rad/s", "torque": "N·m", "tracking_rms": "rad",
                  "policy_target": "rad", "motor_temperature": "°C", "mos_temperature": "°C",
                  "voltage": "V", "fault_code": ""}
    for i in range(count):
        elapsed = i if i < 4 else i + 5
        when = (start + timedelta(seconds=elapsed)).isoformat()
        values = {"joint.27.torque": None if i == 2 else 10 + i, "battery.current": -2.5,
                  "imu.angular_velocity.z": None}
        units = {"joint.27.torque": "N·m", "battery.current": "A", "imu.angular_velocity.z": "rad/s"}
        if full_axes:
            for axis in range(28):
                for quantity, unit in quantities.items():
                    key = f"joint.{axis}.{quantity}"
                    units[key] = unit
                    values.setdefault(key, (axis + 1) * (i - 2))
            for key, unit, value in (("imu.quaternion.w", "", 1.0), ("battery.soc", "%", 82),
                                     ("battery.voltage", "V", 46)):
                units[key], values[key] = unit, value
        sample = dict(source_kind="simulated", stream_id="record", observed_at=when, source_at=when,
                      values=values, units=units,
                      missing_reasons={k: "no_data" for k, v in values.items() if v is None}, ages_ms={})
        rows.append(("motion", i + 1, when, elapsed, encode_payload(sample)))
    info = FactorySegmentInfo(segment_id=uid, sn=sn, robot_id=robot, source_kind="simulated",
                              test_type=kind, policy="fixture", state="sealed", started_at=start,
                              ended_at=start + timedelta(seconds=rows[-1][3]), event_count=0,
                              sampling_hz={"motion": 1, "health": 1},
                              sample_counts={"motion": count, "health": 0}, valid_counts={"motion": count, "health": 0},
                              missing_counts={"imu.angular_velocity.z": count, "joint.27.torque": 1}).model_dump(mode="json")
    path = source / "segment.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value BLOB);
            CREATE TABLE samples(group_name TEXT,sequence INTEGER,observed_at TEXT,elapsed_seconds REAL,payload BLOB);
            CREATE TABLE events(sequence INTEGER,observed_at TEXT,payload BLOB);
        """)
        db.executemany("INSERT INTO metadata VALUES(?,?)", [("schema_version", json.dumps(info["schema_version"])),
                                                           ("segment", json.dumps(info))])
        db.executemany("INSERT INTO samples VALUES(?,?,?,?,?)", rows)
        if summary:
            duration = rows[-1][3]
            original = {"schema_version": "rp1.factory.key-data.v1", "duration_seconds": duration,
                        "recording_mode": "key_data", "metrics": {"joint.27.torque": {
                            "unit": "N·m", "observations": 30, "valid": 28, "missing": 2,
                            "minimum": -10, "maximum": 80, "mean": 22, "maximum_age_ms": 18,
                            "first_valid_elapsed": .1, "last_valid_elapsed": duration,
                            "maximum_valid_gap_seconds": 2.4}}, "exception_count": 0, "exception_windows": []}
            if full_axes:
                for axis in range(28):
                    for quantity, unit in quantities.items():
                        key = f"joint.{axis}.{quantity}"
                        original["metrics"][key] = {**original["metrics"]["joint.27.torque"], "unit": unit}
            db.executemany("INSERT INTO metadata VALUES(?,?)", [("recording_duration_seconds", json.dumps(duration)),
                                                               ("key_data_summary", encode_payload(original))])
    manifest = {**info, "data_file": "segment.sqlite", "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    file = source / "manifest.json"
    file.write_text(json.dumps(manifest))
    return store.import_segment(file, path)


def test_legacy_statistics_gaps_and_bucket_extrema(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as store:
        segment = imported(store, tmp_path, "standing", count=360)
        report = motion_report(store, segment)
        assert report["test_type"] == "standing" and report["duration_satisfied"] is False
        assert report["statistics_basis"] == "stored_samples"
        metrics = report["metrics"]
        assert metrics["joint.27.torque"]["maximum"] == 369
        assert metrics["joint.27.torque"]["missing"] == 1
        assert metrics["imu.angular_velocity.z"]["valid"] == 0
        assert metrics["imu.angular_velocity.z"]["mean"] is None
        trends = {t["key"]: t["points"] for t in report["trends"]}
        points = trends["joint.27.torque"]
        assert 0 < len(points) <= TREND_BUCKETS
        assert max(p[3] for p in points if p[4]) == 369 and sum(p[5] for p in points) == 360
        assert any(p[6] for p in points) and any(p[4] < p[5] for p in points)
        assert all(p[1] is None for p in trends["imu.angular_velocity.z"])


def test_scoped_bundle_keeps_measured_series_and_prints_running_as_untested(tmp_path):
    sn = "SIM-REPORT"
    with closing(FactoryStore(tmp_path / "factory")) as store:
        walk = imported(store, tmp_path, "walking", summary=True)
        standing = imported(store, tmp_path, "standing")
        rows = {r["row_key"]: r for r in store.report_rows(sn)}
        store.save_report_edits(sn, [{"row_key": k, "source_token": rows[k]["source_token"], "fields": {"verdict": "通过"}}
                                     for k in ("SYS-010", "SYS-010/walking")])
        exported = Path(store.export_result_summary(sn, tmp_path / "exports"))
        csv = select_project_rows(exported.read_bytes(), ["SYS-010"])
        csv_sha = hashlib.sha256(csv).hexdigest()
        trace = select_trace_projects(json.loads(Path(str(exported) + ".trace.json").read_bytes()), ["SYS-010"], csv_sha)
        bundle = build_bundle(store, sn, csv_sha256=csv_sha, trace_sha256=hashlib.sha256(_json(trace).encode()).hexdigest(),
                              selected_cases=["SYS-010"], out_dir=tmp_path / "bundles")
        with tarfile.open(bundle.path) as tar:
            assert not any(standing["segment_id"] in name or name.endswith(".sqlite") for name in tar.getnames())
            path = f'segments/{walk["segment_id"]}/summary.json'
            report = json.load(tar.extractfile(path))
            manifest = json.load(tar.extractfile("manifest.json"))
            assert any(f["kind"] == "segment_key_summary" and f["path"] == path for f in manifest["files"])
            assert report["sha256"] == walk["sha256"] and report["source_kind"] == "simulated"
            assert report["sn"] == sn and report["report_schema"] == "rp1.motion-report.v1"
            assert report["metrics"]["joint.27.torque"]["maximum"] == 80
            torque = next(t for t in report["trends"] if t["key"] == "joint.27.torque")
            assert torque["points"][2][1] is None and torque["points"][4][6] is True
            assert max(p[3] for p in torque["points"] if p[4]) == 15
            assert tar.extractfile("report.pdf").read(4) == b"%PDF"
        html = export_test_report(store, sn, tmp_path, selected_cases=["SYS-010"]).read_text()
        assert "所选项目结论　未完成" in html and "待复核（父项填报通过）" in html
        assert "跑步 / running</td><td>未测试</td><td>0</td><td>无片段，数据未知" in html
        assert "joint.27.torque" in html and "实测趋势" in html and "模拟数据" in html
        assert "SYS-009" not in html


def test_self_check_compares_previous_real_reading_on_same_sample(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as store:
        for sn, day, temp in (("SIM-REPORT", 2, 55.321), ("SIM-OTHER", 3, 77.789), ("SIM-REPORT", 4, 63.456)):
            store.save_board_snapshot(sn, "SIM-PRINT", "simulated", {"RP001": {
                "id": "RP001", "report_id": str(uuid4()), "robot_id": "SIM-PRINT", "source_kind": "simulated",
                "result": "pass", "tui_version": "fixture", "created_at": f"2026-01-{day:02}T09:00:00+00:00", "message": "",
                "details": {"zones": [{"sensor": "fixture", "temperature_c": temp}], "limit_c": 90}}})
        html = export_test_report(store, "SIM-REPORT", tmp_path, selected_cases=["SYS-001"]).read_text()
        assert html.index("63.456") < html.index("55.321")
        assert "77.789" not in html and "历史对照" in html and "无同样品历史读数" in html


def test_mixed_legacy_identity_is_refused_before_print_or_upload(tmp_path):
    import pytest

    with closing(FactoryStore(tmp_path / "factory")) as store:
        seg = imported(store, tmp_path, "walking")
        for robot in (seg["robot_id"], "OTHER-ROBOT"):
            with store.db:
                store.db.execute("INSERT OR REPLACE INTO robot_sample_binding VALUES(?,?,?)", (seg["sn"], robot, 0))
            with pytest.raises(ValueError, match="机器人或数据来源"):
                export_test_report(store, seg["sn"], tmp_path)
            with pytest.raises(ValueError, match="机器人或数据来源"):
                store.export_result_summary(seg["sn"], tmp_path)
        assert store.list_segments(seg["sn"])[0]["sha256"] == seg["sha256"]


def test_28_axis_stunt_file_is_historical_only(tmp_path):
    with closing(FactoryStore(tmp_path / "factory")) as store:
        segment = imported(store, tmp_path, "stunt", summary=True)
        store.set_model_dof(segment["sn"], 28)
        report = export_test_report(store, segment["sn"], tmp_path, selected_cases=["SYS-011"]).read_text()
        assert "UFO 特技 / stunt</td><td>不适用</td><td>0</td><td>不适用" in report
        assert segment["sha256"] not in report
        current = next(r for r in store.report_rows(segment["sn"]) if r["case_code"] == "SYS-011")
        assert not current["evidence"] and current["verdict"] == "不适用"
        assert store.list_segments(segment["sn"])[0]["sha256"] == segment["sha256"]


def test_long_motion_retests_still_fit_csv_and_scoped_trace_rebuild(tmp_path, monkeypatch):
    import csv

    from rp1_monitor import factory_trace_upload, factory_traceability
    from rp1_monitor.factory_bridge import CSV_COLUMNS
    from rp1_monitor.factory_result_summary import _csv_rows, _rules

    sn = "SIM-REPORT"
    with closing(FactoryStore(tmp_path / "factory")) as store:
        for _ in range(8):
            imported(store, tmp_path, "walking", summary=True, full_axes=True)
        detailed = {r["row_key"]: r for r in store.report_rows(sn)}
        assert len(detailed["SYS-010/walking"]["actual_result"]) > 65536
        original = Path(store.export_result_summary(sn, tmp_path / "exports"))
        with original.open(encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            assert tuple(reader.fieldnames) == CSV_COLUMNS
            assert all(len(v) <= 65536 for r in reader for v in r.values())
        size = Path(str(original) + ".trace.json").stat().st_size
        # Force the transport threshold for this synthetic fixture without
        # changing the production 8 MiB limit or adding a bulky fixture file.
        monkeypatch.setattr(factory_trace_upload, "MAX_TRACE_BYTES", size - 1024)
        second = Path(store.export_result_summary(sn, tmp_path / "exports"))
        raw = second.read_bytes()
        audit_raw = factory_trace_upload.read_trace(second, raw)
        assert audit_raw and len(audit_raw) < size - 1024
        audit = json.loads(audit_raw)
        bound = next(h for h in audit["source_history"] if h["record_id"] == detailed["SYS-010/walking"]["record_id"])
        inputs = bound["snapshot"]["evidence_inputs"][0]
        assert len(inputs) == 8
        for segment in inputs:
            assert segment["summary"]["report_summary_path"] == f'segments/{segment["segment_id"]}/summary.json'
            assert len(segment["summary"]["key_data_summary_sha256"]) == 64
        partial = select_project_rows(raw, ["SYS-010"])
        sha = hashlib.sha256(partial).hexdigest()
        rebuilt = factory_traceability.manifest(store.db, sn, _csv_rows(store, sn), sha, _rules()["_source_sha256"])
        assert select_trace_projects(rebuilt, ["SYS-010"], sha) == select_trace_projects(audit, ["SYS-010"], sha)
        unchanged = store.db.execute("SELECT snapshot FROM report_source_history WHERE record_id=?",
                                     (bound["record_id"],)).fetchone()[0]
        assert "joint.27.torque" in unchanged and "report_summary_path" not in unchanged


def test_representative_statistics_and_four_plots_keep_true_all_axis_extrema():
    from rp1_monitor.factory_report_channels import report_channels

    metrics = {}
    for axis in range(28):
        for name in ("position", "velocity", "torque", "tracking_rms", "policy_target", "voltage", "fault_code",
                     "motor_temperature", "mos_temperature"):
            metrics[f"joint.{axis}.{name}"] = {"minimum": 1, "maximum": 2, "valid": 2, "missing": 0}
    metrics["joint.26.torque"]["minimum"] = -31
    metrics["joint.27.velocity"]["maximum"] = 44
    metrics["joint.9.voltage"]["maximum_valid_gap_seconds"] = 53
    metrics["joint.22.motor_temperature"]["maximum"] = 72
    metrics["joint.24.position"].update(minimum=None, maximum=None, valid=0, missing=11)
    for key in ("battery.current", "battery.voltage", "battery.soc", *("imu.quaternion." + c for c in "xyzw")):
        metrics[key] = dict(minimum=0, maximum=1, valid=2, missing=0)
    trends = [{"key": k, "points": [[0, v["minimum"], v["minimum"], v["maximum"], v["valid"], 2, False]]}
              for k, v in metrics.items()]
    selected, curves = report_channels(metrics, list(reversed(trends)))
    assert len(metrics) == 259 and len(selected) == 12
    assert set(selected) >= {"joint.26.torque", "joint.27.velocity", "joint.9.voltage",
                             "joint.22.motor_temperature", "joint.24.position"}
    assert curves == ["battery.voltage", "imu.quaternion.w", "joint.26.torque", "joint.27.velocity"]
    assert "缺失" in selected["joint.24.position"]
