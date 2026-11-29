"""A portable, offline report for one formal whole-robot sample."""

import os
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path
from uuid import uuid4

from .factory_store import (
    BATTERY_SWAP_STAGES,
    STATUS_NAMES,
    _svg,
    _sync_directory,
    _verify_file,
    is_free_session,
)
from .factory_test_catalog import MOTION_CASE_CODES


def _text(value):
    if value is None or value == "":
        return "—"
    return escape(str(value))


def _table(headers, records, empty):
    body = ["<tr>" + "".join(f"<td>{_text(cell)}</td>" for cell in row) + "</tr>" for row in records]
    if not body:
        return f"<p>{escape(empty)}</p>"
    return ("<table><thead><tr>" + "".join(f"<th>{escape(label)}</th>" for label in headers)
            + "</tr></thead><tbody>" + "".join(body) + "</tbody></table>")


def _result_history(db, sn):
    # Legacy installations may have results that predate the append-only summary audit.
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"report_source_history", "report_edit_history"} <= tables:
        return []
    return db.execute("""
        SELECT row_key, observed_at, '来源结果', json_extract(snapshot,'$.verdict'),
               json_extract(snapshot,'$.operator'), json_extract(snapshot,'$.source_kind')
          FROM report_source_history
         WHERE sn=? AND json_extract(snapshot,'$.verdict') NOT IN ('未测试','不适用')
        UNION ALL
        SELECT row_key, changed_at, '人工修改', json_extract(after_json,'$.verdict'), actor, reason
          FROM report_edit_history
         WHERE sn=? AND json_extract(after_json,'$.verdict') IS NOT NULL
           AND json_extract(after_json,'$.verdict') IS NOT json_extract(before_json,'$.verdict')
        ORDER BY 2,1
    """, (sn, sn)).fetchall()


def _motion(store, segment):
    identifier = segment["segment_id"]
    kind = segment["test_type"]
    name = {"standing": "站立", "walking": "行走", "running": "跑步", "stunt": "UFO 特技"}[kind]
    parts = [f"<h3>{MOTION_CASE_CODES[kind]} · {name}</h3>",
             f"<p>机器人 {_text(segment['robot_id'])} · {_text(segment['source_kind'])} · "
             f"策略 {_text(segment.get('policy'))} · 片段 {_text(identifier)}<br>"
             f"{_text(segment['started_at'])} 至 {_text(segment['ended_at'])}</p>"]
    try:
        _verify_file(store.packages / identifier / "segment.sqlite", segment["bytes"], segment["sha256"])
        summary = store.segment_summary(identifier)
        counts = segment["valid_counts"]
        parts.append(f"<p>记录时长 {_text(summary['duration_seconds'])} s · 运动有效采样 "
                     f"{_text(counts.get('motion'))} 次 · 健康有效采样 {_text(counts.get('health'))} 次</p>")
        available = [m["key"] for m in store.metrics(identifier) if m["available"]]
        # Include feedback before health channels even when dozens of temperature channels exist.
        motion = []
        for quantity in ("position", "velocity", "torque", "policy_target"):
            candidates = [k for k in available if k.startswith("joint.") and k.endswith("." + quantity)]
            if candidates:
                motion.append(min(candidates, key=lambda k: int(k.split(".")[1])))
        if not motion:
            motion = [k for k in available if k.startswith("imu.")][:3]
        health = [k for k in ("battery.voltage", "battery.current", "battery.soc") if k in available]
        selected = [keys for keys in (motion, health) if keys] or ([available[:3]] if available else [])
        if not selected:
            parts.append("<p>此片段没有有效曲线采样。</p>")
        for keys in selected:
            data = store.curves(identifier, keys, max_points=300)
            ranges = []
            figures = []
            for metric in data["metrics"]:
                key = metric["key"]
                points = [p for p in data["points"] if p["values"][key]["total"]]
                values = [p["values"][key] for p in points if p["values"][key]["valid"]]
                if not values:
                    continue
                stat = summary.get("metrics", {}).get(key, {})
                ranges.append((metric["label"], metric["unit"], stat.get("minimum", min(v["minimum"] for v in values)),
                               stat.get("maximum", max(v["maximum"] for v in values)), stat.get("mean")))
                figures.append(_svg(points, metric))
            parts.append(_table(("指标", "单位", "最小值", "最大值", "记录均值"), ranges, "本组缺少有效数据。"))
            parts.extend(figures)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parts.append(f'<p class="alert">本片段证据无法读取或校验失败。{_text(exc)}</p>')
    return "".join(parts)


def _battery(check, observations):
    sessions = {o["observation_id"]: o["session_id"] for o in observations}
    def history():
        for entry in check["history"]:
            linked = dict.fromkeys(sessions.get(i, i) for i in entry.get("soc_observation_ids", []))
            yield entry["observed_at"], STATUS_NAMES[entry["status"]], entry["notes"], "\n".join(linked)
    def readings():
        for obs in observations:
            backup = obs.get("stage") == "backup"
            yield (obs["session_id"], obs["robot_id"], obs["source_kind"],
                   BATTERY_SWAP_STAGES.get(obs.get("stage"), obs["event"]), obs["sampled_at"], obs["received_at"],
                   "小电池无 SOC" if backup else obs.get("soc"), None if backup else obs.get("voltage"),
                   None if backup else obs.get("current"), obs.get("uptime_seconds"), obs.get("continuity"))
    return ("<h2>SYS-008 · 热换电</h2>" +
            _table(("人工确认时间", "结论", "现场备注", "关联换电会话"), history(), "没有保存换电人工结论。") +
            _table(("会话", "机器人", "来源", "阶段 / 事件", "原采样时间", "接收时间", "SOC / %",
                    "电压 / V", "电流 / A", "主控运行 / s", "连续性记录"), readings(), "没有保存换电观测数据。"))


_STYLE = """
body{font:15px/1.5 system-ui,sans-serif;color:#162d42;margin:32px auto;max-width:1120px;padding:0 24px}
h1{margin-bottom:4px}h2{border-bottom:2px solid #275e88;margin-top:2em}h3{margin-top:2em}
table{border-collapse:collapse;width:100%;margin:12px 0 20px;font-size:.88em}
th,td{border:1px solid #c9d6df;text-align:left;vertical-align:top;padding:6px;overflow-wrap:anywhere;white-space:pre-line}
th{background:#edf3f7}tbody tr:nth-child(even){background:#f8fafb}svg{width:100%;max-width:800px;display:block}
.alert{color:#842c12;font-weight:bold}a{color:#16517c}
@media print{body{margin:0;font-size:10pt;padding:0}thead{display:table-header-group}svg,tr{break-inside:avoid}h2,h3{break-after:avoid}}
"""


def _local_report_only(url):
    raise ValueError("整机报告仅使用内嵌数据")


def export_test_report(store, sn, output_dir, *, file_format="html", generated=None, selected_cases=None):
    if file_format not in ("html", "pdf"):
        raise ValueError("报告格式须为 HTML 或 PDF")
    sn = store.validate_sn(sn)
    if store.free_test or is_free_session(sn):
        raise ValueError("自由测试只保存本地临时结果")
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        rows = store.report_rows(sn)
        check = store.functional_checks(sn)["battery_hot_swap"]
        observations = store.soc_observations(sn)
        segments = store.list_segments(sn)
        history = _result_history(store.db, sn)
        identity = store.sn_identity(sn) or {}
    generated = generated or datetime.now().astimezone()
    if selected_cases is not None:
        rows = [r for r in rows if r["case_code"] in selected_cases]
        if not rows:
            raise ValueError("报告没有所选项目")
        history = [r for r in history if r[0].split("/", 1)[0] in selected_cases]
        segments = [s for s in segments if MOTION_CASE_CODES[s["test_type"]] in selected_cases]
        if "SYS-008" not in selected_cases:
            observations = []
    projects = [r for r in rows if r["level"] == "项目"]
    totals = Counter(r["verdict"] for r in projects)
    simulated = (identity.get("source_kind") == "simulated" or
                 any(r.get("source_kind") == "simulated" for r in [*rows, *segments, *observations]))
    print_style = (Path(__file__).parent / "data/factory-report-print.css").read_text(encoding="utf-8")
    body_class = "simulated" if simulated else "real"
    parts = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
             f'<title>RP1 整机测试报告 · {_text(sn)}</title><style>{_STYLE}{print_style}</style></head><body class="{body_class}">',
             f"<h1>RP1 整机测试报告</h1><p>样品 SN <b class='sample-id'>{_text(sn)}</b> · {_text(rows[0]['model'])} · "
             f"机器人 {_text(identity.get('robot_id'))} · 上位机 {_text(rows[0]['station_id'])}<br>"
             f"生成时间 {generated.isoformat(timespec='seconds')}</p>"]
    if selected_cases is not None:
        parts.append("<p>本次上传项目：" + _text("、".join(sorted(selected_cases))) + "</p>")
    if simulated:
        parts.append('<p class="alert">包含模拟数据（simulated），实机验收请核对来源。</p>')
    parts.extend(['<section class="overview"><h2>测试项目</h2><p>' + "　".join(f"{_text(k)} {v} 项" for k, v in totals.items()) + "</p>",
                  _table(("编号", "项目", "最终结论", "测试人员", "开始时间", "结束时间"),
                         ((r["case_code"], r["test_name"], r["verdict"], r["operator"], r["started_at"], r["ended_at"])
                          for r in projects), "暂无项目。"), '</section><section class="details"><h2>逐项结果与关键数据</h2>'])
    for r in rows:
        actual = "\n".join(filter(None, (r.get("zero_reference_summary"), r.get("soc_summary"), r["actual_result"], r.get("robot_subitem_summary"))))
        parts.append(f"<article><h3>{_text(r['row_key'])} · {_text(r['test_name'])}</h3>")
        parts.append(_table(("来源", "来源结论", "最终结论", "实际结果", "测试标准", "备注"),
                            [(r["source_kind"], r.get("original_verdict", r["verdict"]), r["verdict"],
                              actual, r["criterion"], "\n".join(filter(None, (r["notes"], r.get("robot_summary")))))], "") + "</article>")
    parts.extend(['</section><section class="audit"><h2>结论历史</h2>',
                  _table(("项目 / 来源 ID", "上位机记录时间", "记录类型", "当时结论", "人员 / 账号", "来源或改判原因"),
                         history, "没有已归档的结论变更记录。"), "</section>"])
    if selected_cases is None or set(selected_cases).intersection(MOTION_CASE_CODES.values()):
        parts.append('<section class="motion"><h2>运动记录与曲线</h2>')
        if segments:
            parts.append("<p>曲线按片段展示。横轴为记录开始后的秒数，纵轴单位见图。折线显示分桶均值，竖线标记桶内极值，采样缺失处保留断点。</p>")
            parts.extend(_motion(store, seg) for seg in segments)
        else:
            parts.append("<p>本机尚未取回此 SN 的运动片段。</p>")
        parts.append("</section>")
    if selected_cases is None or "SYS-008" in selected_cases:
        parts.extend(['<section class="battery">', _battery(check, observations), "</section>"])
    parts.append("</body></html>")
    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    label = "".join(c if c.isalnum() or c in "._-" else "_" for c in sn[:40])
    name = f"RP1-整机测试报告-{label}-{generated:%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.{file_format}"
    path = output / name
    with tempfile.TemporaryDirectory(dir=output, prefix=".report-") as temporary:
        draft = Path(temporary) / f"report.{file_format}"
        with draft.open("xb") as stream:
            os.chmod(draft, 0o600)
            if file_format == "pdf":
                from weasyprint import HTML

                HTML(string="".join(parts), url_fetcher=_local_report_only).write_pdf(stream)
            else:
                stream.writelines(part.encode("utf-8") for part in parts)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(draft, path)
        _sync_directory(output)
    return path
