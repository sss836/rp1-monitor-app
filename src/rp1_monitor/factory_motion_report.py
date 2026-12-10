"""Verified per-segment statistics and bounded trends for print and archive."""

import json
import logging
import math
import sqlite3

from .factory_store import _open_evidence, _sample, _verify_file
from .logging_setup import new_incident
from .models import metric_spec

TREND_BUCKETS = 120


def _stats(unit):
    return dict(unit=unit, observations=0, valid=0, missing=0, minimum=None, maximum=None,
                mean=None, first_valid_elapsed=None, last_valid_elapsed=None,
                maximum_valid_gap_seconds=None, maximum_age_ms=None)


def _observe(stat, elapsed, value, age):
    stat["observations"] += 1
    if age is not None:
        if type(age) not in (int, float) or not math.isfinite(age) or age < 0:
            raise ValueError("片段样本含无效数据年龄")
        stat["maximum_age_ms"] = max(age, stat["maximum_age_ms"] or 0)
    if value is None:
        stat["missing"] += 1
        return
    stat["valid"] += 1
    if stat["valid"] == 1:
        stat.update(minimum=value, maximum=value, mean=value, first_valid_elapsed=elapsed)
    else:
        stat["minimum"] = min(value, stat["minimum"])
        stat["maximum"] = max(value, stat["maximum"])
        stat["mean"] += (value - stat["mean"]) / stat["valid"]
        stat["maximum_valid_gap_seconds"] = max(elapsed - stat["last_valid_elapsed"],
                                                stat["maximum_valid_gap_seconds"] or 0)
    stat["last_valid_elapsed"] = elapsed


def motion_report(store, segment):
    """Never infer an action, performance verdict or values across a missing interval."""
    uid = segment["segment_id"]
    path = store.packages / uid / "segment.sqlite"
    _verify_file(path, segment["bytes"], segment["sha256"])
    summary = store.segment_summary(uid)
    observed = summary.get("metrics", {})
    rates = summary.get("trend_hz") or segment["sampling_hz"]
    stats, series, previous, slots = {}, {}, {}, {}
    with _open_evidence(path) as db:
        has_duration = db.execute("SELECT 1 FROM metadata WHERE key='recording_duration_seconds'").fetchone()
        first, last = db.execute("SELECT MIN(elapsed_seconds),MAX(elapsed_seconds) FROM samples").fetchone()
        rows = db.execute("""SELECT group_name,sequence,observed_at,elapsed_seconds,payload
                               FROM samples ORDER BY elapsed_seconds,group_name,sequence""")
        for row in rows:
            sample = _sample(row, segment)
            group, sequence, _, elapsed, _ = row
            slot = min(TREND_BUCKETS - 1, int((elapsed - first) / (last - first) * TREND_BUCKETS)) if last > first else 0
            rate = rates.get(group) if isinstance(rates, dict) else None
            period = 1 / rate if type(rate) in (int, float) and math.isfinite(rate) and rate > 0 else None
            stream = sample.get("stream_id")
            for key, value in sample["values"].items():
                if key not in series:
                    unit = sample.get("units", {}).get(key, metric_spec(key)["unit"])
                    series[key] = dict(key=key, label=metric_spec(key)["label"], unit=unit, points=[])
                    if key not in observed:
                        stats[key] = _stats(unit)
                if key in sample.get("units", {}) and sample["units"][key] != series[key]["unit"]:
                    raise ValueError("同一片段指标单位发生变化，无法合并统计")
                if key in stats:
                    _observe(stats[key], elapsed, value, sample.get("ages_ms", {}).get(key))
                prev = previous.get(key)
                gap = prev is not None and (group != prev[0] or sequence != prev[1] + 1
                                            or period is None or elapsed - prev[2] > 3 * period or stream != prev[3])
                previous[key] = group, sequence, elapsed, stream
                points = series[key]["points"]
                if slots.get(key) != slot:
                    points.append([elapsed, None, None, None, 0, 0, False])
                    slots[key] = slot
                bucket = points[-1]
                bucket[0] = elapsed
                bucket[5] += 1
                bucket[6] |= gap
                if value is not None:
                    bucket[4] += 1
                    if bucket[4] == 1:
                        bucket[1:4] = [value, value, value]
                    else:
                        bucket[1] += (value - bucket[1]) / bucket[4]
                        bucket[2] = min(bucket[2], value)
                        bucket[3] = max(bucket[3], value)
    metrics = {}
    for key, stat in sorted({**stats, **observed}.items()):
        try:
            spec = metric_spec(key)
        except (KeyError, IndexError, ValueError):
            spec = dict(label=key, unit=None)
        if key in series and "unit" in stat and stat["unit"] != series[key]["unit"]:
            raise ValueError("统计与趋势的指标单位不一致")
        metrics[key] = {**stat, "label": spec["label"], "unit": stat.get("unit", spec["unit"]),
                        "statistics_basis": "collector_observations" if key in observed else "stored_samples"}
    identity = {key: segment[key] for key in ("segment_id", "sn", "robot_id", "source_kind", "test_type",
                "started_at", "ended_at", "state", "policy", "sha256", "sample_counts", "valid_counts", "missing_counts",
                "event_count")}
    return {**summary, **identity, "report_schema": "rp1.motion-report.v1", "metrics": metrics,
            "duration_basis": ("unknown" if summary["duration_seconds"] is None else
                               "recording_duration_seconds" if has_duration else "last_recorded_elapsed"),
            "statistics_basis": "collector_observations" if observed else "stored_samples",
            "trends": [series[k] for k in sorted(series)]}


def motion_torque_coverage(store, sn):
    """Review the same source snapshots and per-axis metrics the upload will carry."""
    from .factory_result_summary import report_rows
    from .robot_result_sync import MOTION_ROWS

    with store.lock:
        dof = store.model_dof(sn)
        rows = report_rows(store, sn)
        coverage = {kind: [] for kind in MOTION_ROWS.values() if kind != "stunt" or dof == 24}
        for row in rows:
            kind = MOTION_ROWS.get(row["row_key"])
            if kind not in coverage:
                continue
            record = store.db.execute(
                """SELECT snapshot FROM report_source_history WHERE sn=? AND row_key=?
                   AND source_token=? AND record_id=?""",
                (sn, row["row_key"], row["source_token"], row["record_id"]),
            ).fetchone()
            inputs = json.loads(record[0])["evidence_inputs"] if record else []
            if not inputs or not isinstance(inputs[0], list):
                continue
            for segment in inputs[0]:
                result = {key: segment[key] for key in ("segment_id", "started_at", "ended_at")}
                result.update(expected_axes=dof, missing_axes=[], partial_axes=[], unknown_axes=[])
                coverage[kind].append(result)
                try:
                    metrics = motion_report(store, segment)["metrics"]
                except (ValueError, OSError, sqlite3.Error):
                    incident = new_incident()
                    logging.getLogger("rp1.factory").exception(
                        "factory.motion_torque_coverage_failed", extra={"incident": incident, "sn": sn},
                    )
                    result["error"] = f"力矩统计无法核对（诊断编号 {incident}）。"
                    continue
                for axis in range(dof):
                    stat = metrics.get(f"joint.{axis}.torque")
                    if stat is None:
                        result["unknown_axes"].append(axis)
                    elif not stat["valid"]:
                        result["missing_axes"].append(axis)
                    elif stat["missing"]:
                        result["partial_axes"].append(axis)
        return coverage
