"""A portable, offline report for one formal whole-robot sample."""

import json
import logging
import os
import re
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime
from html import escape
from itertools import zip_longest
from pathlib import Path
from uuid import uuid4

from .board_check_view import board_check_view
from .factory_bridge import (
    RUNNING_NOT_APPLICABLE_NOTE,
    applicable_walking_verdict,
    running_not_applicable,
)
from .factory_duration_policy import (
    STANDING_MINIMUM_SECONDS,
    STANDING_REVIEW_END,
    STANDING_REVIEW_START,
    duration_status,
)
from .factory_motion_report import motion_report
from .factory_report_channels import report_channels
from .factory_store import (
    BATTERY_SWAP_STAGES,
    STATUS_NAMES,
    _sync_directory,
    is_free_session,
)
from .factory_test_catalog import MOTION_CASE_CODES
from .logging_setup import new_incident


def _text(value):
    if value is None or value == "":
        return "—"
    return escape(str(value))


def _cells(value):
    # Split long evidence and notes into printable continuations.
    raw = str(value) if value is not None and value != "" else "—"
    pending = []
    for line in raw.split("\n"):
        for start in range(0, max(1, len(line)), 260):
            part = line[start:start + 260]
            if pending and (sum(map(len, pending)) + len(part) > 320 or len(pending) >= 7):
                yield "\n".join(pending)
                pending = []
            pending.append(part)
    if pending:
        yield "\n".join(pending)


def _table(headers, records, empty, css=""):
    body = []
    for row in records:
        for cells in zip_longest(*(_cells(cell) for cell in row), fillvalue=""):
            body.append("<tr>" + "".join(f"<td>{escape(value)}</td>" for value in cells) + "</tr>")
    if not body:
        return f"<p>{escape(empty)}</p>"
    return (f'<table class="{css}"><thead><tr>' + "".join(f"<th>{escape(label)}</th>" for label in headers)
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


_MOTION = {"standing": ("站立", "SYS-009"), "walking": ("行走", "SYS-010/walking"),
           "running": ("跑步", "SYS-010/running"), "stunt": ("UFO 特技", "SYS-011")}
_STANDING_REVIEW = re.compile(
    rf"^{STANDING_REVIEW_START}\r?\n实际采集时长 ([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?) 秒\r?\n"
    rf"复核人 ([^\r\n]+)\r?\n复核理由 ([^\r\n]+)\r?\n{STANDING_REVIEW_END}\r?$",
    re.MULTILINE,
)


def _number(value):
    return format(value, ".6g") if isinstance(value, float) else value


def _plot(trend):
    points = trend["points"]
    valid = [p for p in points if p[4]]
    if not valid:
        return ""
    lo, hi = min(p[2] for p in valid), max(p[3] for p in valid)
    t0, t1 = points[0][0], points[-1][0]

    def x(t):
        return 51 + (t - t0) / (t1 - t0) * 265 if t1 > t0 else 51

    def y(v):
        return 83 - (v - lo) / (hi - lo) * 65 if hi > lo else 50

    extrema, line, dots = [], [], []
    connected = False
    for t, avg, minimum, maximum, count, total, gap in points:
        if count:
            px = x(t)
            extrema.append(f"M{px:.2f},{y(minimum):.2f}V{y(maximum):.2f}")
            coord = f"{px:.2f},{y(avg):.2f}"
            joined = connected and not gap and count == total
            line.append(("L" if joined else "M") + coord)
            if not joined:
                dots.append(f'<circle cx="{px:.2f}" cy="{y(avg):.2f}" r="1.7"/>')
        connected = bool(count and count == total)
    title = _text(trend["label"]) + (f' ({_text(trend["unit"])})' if trend["unit"] else "")
    return (f'<div class="chart"><b>{title}</b><svg viewBox="0 0 330 104" role="img" aria-label="{title}">'
            '<path d="M50 14V85H317" stroke="black" fill="none"/>'
            f'<text x="47" y="{22 if hi != lo else 53}" text-anchor="end">{hi:.5g}</text>'
            + (f'<text x="47" y="83" text-anchor="end">{lo:.5g}</text>' if hi != lo else "")
            + f'<text x="50" y="100">{t0:.4g} s</text>'
            + (f'<text x="317" y="100" text-anchor="end">{t1:.4g} s</text>' if t1 != t0 else "")
            + f'<path d="{" ".join(extrema)}" stroke="black" stroke-width=".7" fill="none"/>'
            f'<path d="{" ".join(line)}" stroke="black" stroke-width="1.5" fill="none"/>'
            + "".join(dots) + '</svg></div>')


def _motion(store, segment, motion_files):
    uid, kind = segment["segment_id"], segment["test_type"]
    name, row_key = _MOTION[kind]
    parts = [f'<h3>{row_key} · {name} ({kind})</h3>',
             f"<p>机器人 {_text(segment['robot_id'])} · 来源 {_text(segment['source_kind'])} · "
             f"策略标签 {_text(segment.get('policy'))} · 状态 {_text(segment['state'])}<br>"
             f"{_text(segment['started_at'])} 至 {_text(segment['ended_at'])}<br>片段 {_text(uid)}"
             f"<br>原件 SHA256 {_text(segment['sha256'])}</p>"]
    try:
        report = json.loads(motion_files[uid]) if motion_files is not None else motion_report(store, segment)
    except (ValueError, OSError, sqlite3.Error) as exc:
        incident = new_incident()
        logging.getLogger("rp1.factory").exception("factory.report_segment_unavailable", extra={"incident": incident})
        return "".join(parts) + f'<p>本片段证据无法读取或校验失败。{_text(exc)}（诊断编号 {incident}）</p>'
    counts, totals = segment["valid_counts"], segment["sample_counts"]
    parts.append(_table(("记录时长 / s", "时长要求", "运动有效 / 采样", "健康有效 / 采样", "异常次数"),
                        [(_number(report["duration_seconds"]), duration_status(report),
                          f'{counts.get("motion", "—")} / {totals.get("motion", "—")}',
                          f'{counts.get("health", "—")} / {totals.get("health", "—")}',
                          report.get("exception_count"))], ""))
    if report["duration_basis"] == "last_recorded_elapsed":
        parts.append("<p>旧片段未保存独立停止计时，表中秒数为末个已存样本相对开始的时刻。</p>")
    torque = []
    for axis in range(store.model_dof(segment["sn"])):
        stat = report["metrics"].get(f"joint.{axis}.torque")
        label = f"J{axis:02d}"
        if stat is None:
            torque.append((label, None, None, None, None, None, None, "无力矩通道"))
            continue
        status = "无有效观测" if not stat["valid"] else "部分采样缺失" if stat["missing"] else "有有效观测"
        torque.append((label, stat.get("unit"), *(_number(stat.get(k)) if stat["valid"] else None
                                                for k in ("minimum", "mean", "maximum")),
                       stat["valid"], stat["missing"], status))
    parts.append("<h4>逐关节上报力矩通道（ROS effort）</h4><p>归档单位按原件保留。此字段为关节反馈，实际物理单位待核，不作为实测力矩判定。</p>")
    parts.append(_table(("关节", "归档单位", "最小值", "均值", "最大值", "有效次数", "缺失次数", "证据状态"),
                        torque, "", "stats"))
    if report.get("exception_windows"):
        def events():
            for window in report["exception_windows"]:
                event = window.get("event") or {}
                yield (_number(window.get("elapsed_seconds")), event.get("source"), event.get("metric"),
                       event.get("value"), event.get("source_at"),
                       json.dumps(event, ensure_ascii=False, sort_keys=True))
        parts.append("<h4>已保存的异常窗口</h4>")
        parts.append(_table(("经过时间 / s", "来源", "指标", "读数", "来源时间", "事件原文"), events(), ""))
        parts.append(f'<p>另有 {_text(report.get("exception_windows_omitted"))} 次异常未保存前后快照。</p>')
    basis = "采集端观测" if report["statistics_basis"] == "collector_observations" else "片段内保存的样本"
    if {s["statistics_basis"] for s in report["metrics"].values()} == {"collector_observations", "stored_samples"}:
        basis = "采集端观测；缺少采集端统计的指标按保存的样本计算，见指标栏标记"
    stats, charts = report_channels(report["metrics"], report["trends"])
    all_stats = list(report["metrics"].values())
    missing = sum(s["missing"] for s in all_stats)
    partial = sum(s["missing"] > 0 for s in all_stats)
    absent = sum(s["valid"] == 0 for s in all_stats)
    parts.append(f'<p>共 {len(all_stats)} 个统计通道，其中 {partial} 个有缺失、{absent} 个无有效观测，'
                 f'累计缺失 {missing} 次指标观测。正文列出 {len(stats)} 项代表统计和 {len(charts)} 条实测趋势。'
                 '全通道统计和趋势保存在本段证据中。</p>')
    parts.append(f'<h4>指标统计</h4><p>统计来源为{basis}。时刻从本段开始计，缺失值记为“—”。</p>')
    records = []
    for key, reason in stats.items():
        stat = report["metrics"][key]
        label = f'{stat["label"]} {stat["unit"] or ""}\n{key}\n{reason}'
        if stat["statistics_basis"] != report["statistics_basis"]:
            label += "\n按保存样本"
        times = [stat.get(k) for k in ("first_valid_elapsed", "last_valid_elapsed")]
        records.append((label, _number(stat.get("minimum")), _number(stat.get("maximum")),
                        _number(stat.get("mean")), f'{stat["valid"]} / {stat["missing"]}',
                        " / ".join("—" if t is None else str(_number(t)) for t in times),
                        _number(stat.get("maximum_valid_gap_seconds")), _number(stat.get("maximum_age_ms"))))
    parts.append(_table(("指标 / 单位", "最小值", "最大值", "均值", "有效 / 缺失", "首 / 末有效 (s)",
                         "最大间隔 (s)", "最大数据年龄 (ms)"), records, "本片段没有可核对的指标统计。", "stats"))
    series = {t["key"]: t for t in report["trends"]}
    charts = [_plot(series[key]) for key in charts]
    if charts:
        parts.append("<h4>实测趋势</h4><p>横轴为本段经过秒数，纵轴为各图所示单位。折线为分桶均值，竖线为桶内极值，缺失或断流处断开。</p>")
        for i in range(0, len(charts), 2):
            parts.append('<div class="pair">' + "".join(charts[i:i+2]) + '</div>')
    else:
        parts.append("<p>此片段没有有效曲线采样。</p>")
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
            def reading(field):
                value = obs.get(field)
                return str(value) if value is not None else "—"
            power = ("小电池无 SOC" if backup else
                     f'SOC　{reading("soc")}%\n电压　{reading("voltage")} V\n电流　{reading("current")} A')
            yield (f'{obs["session_id"]}\n{obs["robot_id"]} · {obs["source_kind"]}',
                   BATTERY_SWAP_STAGES.get(obs.get("stage"), obs["event"]),
                   f'采样　{obs["sampled_at"]}\n接收　{obs["received_at"]}', power,
                   f'{reading("uptime_seconds")} s\n{reading("continuity")}')
    return ("<h2>SYS-008 · 热换电记录</h2>" +
            _table(("人工确认时间", "结论", "现场备注", "关联换电会话"), history(), "没有保存换电人工结论。") +
            _table(("会话 / 机器人 / 来源", "阶段 / 事件", "时间", "电池读数", "主控运行 / 连续性"),
                   readings(), "没有保存换电观测数据。"))


def _comparison(board, row):
    if not board:
        return "无同样品历史读数"
    entries = [h for h in board["history"] if h["id"] == row["source_id"]]
    # Import order can differ from observation order.
    current = entries[-1]["created_at"] if entries else None
    if row.get("robot_summary"):
        current = row["ended_at"]
    if not current:
        return "无同样品历史读数"
    try:
        cutoff = datetime.fromisoformat(current.replace("Z", "+00:00"))
        dated = [(datetime.fromisoformat(h["created_at"].replace("Z", "+00:00")), h) for h in entries]
        prior = max((item for item in dated if item[0] < cutoff), key=lambda item: item[0], default=None)
    except (TypeError, ValueError):
        prior = None
    if prior is None:
        return "无同样品历史读数"
    prior = prior[1]
    view = board_check_view(row["source_id"], prior)
    return "\n".join([prior["created_at"], view.summary, *view.readings])


def _actual(row):
    from .factory_result_summary import current_measurement
    from .factory_traceability import compact_motion_text

    actual = "" if running_not_applicable(row) else current_measurement(row)
    if actual and row["category"] == "运控" and row.get("evidence") and not row.get("robot_summary"):
        actual = compact_motion_text(actual, "逐指标统计及趋势见运动记录与曲线。")
    lines = [row.get("zero_reference_summary"), row.get("soc_summary"), actual,
             row.get("robot_subitem_summary"), row.get("robot_summary")]
    notes = row.get("notes")
    if notes and row["row_key"] == "SYS-009" and row["verdict"] in {"通过", "不通过"}:
        notes = _STANDING_REVIEW.sub("", notes).strip()
    if notes:
        lines.append("备注　" + notes)
    if row.get("started_at") or row.get("ended_at"):
        lines.append("时间　" + (row.get("started_at") or "—") + " 至 " + (row.get("ended_at") or "—"))
    if row.get("operator"):
        lines.append("人员　" + row["operator"])
    if row.get("source_kind"):
        lines.append("来源　" + row["source_kind"])
    if row.get("original_verdict") and row["original_verdict"] != row["verdict"]:
        lines.append("来源结论　" + row["original_verdict"])
    return "\n".join(dict.fromkeys(line for line in lines if line))


def _conclusions(projects, rows):
    verdicts = {}
    for project in projects:
        code, verdict = project["case_code"], project["verdict"]
        children = [r for r in rows if r["case_code"] == code and r["level"] == "子项"]
        walking_verdict = applicable_walking_verdict(children) if code == "SYS-010" else None
        if walking_verdict is not None:
            if verdict not in {"不通过", "中断"}:
                verdict = walking_verdict if walking_verdict in {"通过", "不通过", "中断"} else "待复核"
        elif verdict == "通过" and any(r["verdict"] != "通过" for r in children):
            verdict = "不通过" if any(r["verdict"] == "不通过" for r in children) else "待复核"
        verdicts[code] = verdict
    return verdicts


def _standing_review(row):
    if row["verdict"] not in {"通过", "不通过"}:
        return ""
    reviews = _STANDING_REVIEW.findall(row["notes"] or "")
    if not reviews:
        return ""
    duration, reviewer, reason = reviews[-1]
    return '<h3>站立时长人工复核</h3>' + _table(
        ("复核事项", "记录"),
        (("实际采集时长", f"{duration} 秒"), ("时长要求", f"2 小时（{STANDING_MINIMUM_SECONDS} 秒）"),
         ("人工结论", row["verdict"]), ("复核人", reviewer), ("复核理由", reason)),
        "",
    )


def _chapters(rows, board, verdicts):
    children = [r for r in rows if r["case_code"] == "SYS-001" and r["level"] == "子项"]
    groups = ("主控、镜像与通信接口", "USB 与电池管理", "串口、主板、IMU 与 BMS 恢复")
    for i in range(0, len(children), 6):
        yield f'<section><h2>基础自检明细（{i // 6 + 1}/{(len(children) + 5) // 6}）</h2>'
        yield f'<h3>{groups[i // 6]}</h3><p>历史对照取本机此前保存的同样品、同机器人检查记录。</p>'
        yield _table(("项目 / 复核结论", "本次实测", "历史对照", "测试标准"),
                     ((f'{r["source_id"]}\n{r["test_name"]}\n{r["verdict"]}', _actual(r),
                       _comparison(board, r), r["criterion"]) for r in children[i:i+6]), "", "self-check")
        yield "</section>"
    for title, categories in (("主控与标定测试", ("主控", "标定")), ("功能与运控测试", ("功能", "运控"))):
        selected = [r for category in categories for r in rows if r["category"] == category
                    and (r["level"] == "项目" or r["case_code"] != "SYS-001")]
        if not selected:
            continue
        yield f'<section><h2>{title}</h2>'
        records = []
        for r in selected:
            verdict = verdicts[r["case_code"]] if r["level"] == "项目" else r["verdict"]
            actual = _actual(r)
            if verdict != r["verdict"]:
                detail = ("组合项按适用的行走结论判定。" if r["case_code"] == "SYS-010"
                          and any(running_not_applicable(child) for child in selected)
                          else "子项仍有未通过或未完成记录。")
                actual = f"父项填报　{r['verdict']}。{detail}\n{actual}"
            records.append((f'{r["row_key"]}\n{r["test_name"]}\n{verdict}', actual, r["criterion"]))
        yield _table(("测试项目 / 现场结论", "实际测试结果", "测试标准"), records, "", "project-details")
        for row in selected:
            if row["row_key"] == "SYS-009":
                yield _standing_review(row)
        yield "</section>"


def _head_section(snapshot):
    from . import head_gamepad, head_network, head_versions, interactive_head
    from .factory_test_catalog import HEAD_CASE_CODE
    from .head_checks import AV_NAMES, assess_av

    yield "<h2>SYS-014 主控与交互头 Wi-Fi · SYS-015 主控 AP</h2>"
    head_wifi = snapshot["checks"].get("head_wifi", {})
    yield _table(("设备 / 项目", "本轮结果", "说明"),
                 [("SYS-014 主控", snapshot["wireless"].get("SYS-014", "未测试"), "按本轮主控镜像核对"),
                  ("SYS-014 交互头", interactive_head.head_wifi_status(snapshot),
                   " ".join(filter(None, [head_wifi.get("at"), head_wifi.get("note")]))),
                  ("SYS-015 主控 AP", snapshot["wireless"].get("SYS-015", "未测试"), "按本轮主控镜像核对")], "")
    yield f"<h2>{HEAD_CASE_CODE} 交互头联调</h2>"
    capture = snapshot["capture"]
    if not capture:
        yield "<p>本轮尚未读取三板版本，现场测试未登记。</p>"
        return
    yield (f"<p>{_text(snapshot['cycle_id'])} · 版本读取时间 {_text(capture['observed_at'])}<br>"
           f"版本记录 {_text(capture['id'])}</p>")

    def package_rows():
        for board, name in head_versions.NAMES.items():
            info = capture["boards"][board]
            source = " · ".join(filter(None, (info["address"], info["model"])))
            for package in head_versions.PACKAGES[board]:
                target = interactive_head.REQUIRED[board].get(package)
                actual = info["versions"].get(package)
                result = ("仅记录" if not target else "未读到" if not actual else
                          "通过" if actual == target else "不通过")
                yield name, source, package, info["error"] or actual or "未读到", target or "—", result

    def test_rows():
        for key in interactive_head.CHECKS:
            row = snapshot["checks"].get(key, {})
            name, rule = interactive_head.check_label(key, row)
            detail = "\n".join(filter(None, (row.get("at"), row.get("capture_id", "")[:8], row.get("note"))))
            yield name, rule, interactive_head.RESULTS.get(row.get("result"), "未测试"), detail

    yield _table(("板卡", "读取来源", "软件包", "已安装版本", "要求版本", "核对"), package_rows(), "", "head-versions")
    links = snapshot["checks"].get("network", {}).get("pings")
    if links:
        def link_rows():
            for key in head_network.ROUTES:
                row = links[key]
                result = head_network.LABELS[head_network.status(row)]
                yield (head_network.direction(key), f"{row['source']} → {row['target']}",
                       *head_network.readings(row), " ".join(filter(None, (result, row["error"]))))

        yield _table(("方向", "源 IP → 目标 IP", "收/发", "丢包率", "平均延时 (ms)", "结果"),
                     link_rows(), "", "head-links")
    yield _table(("项目", "判据", "本组最新结果", "测试时间、版本记录及备注"), test_rows(), "", "head-results")
    av = snapshot["checks"].get("quick", {})
    if av.get("av"):
        _, items, note = assess_av(av["av"])
        yield "<h3>音视频程序明细</h3><p>" + _text(note) + "</p>"
        yield _table(("项目", "程序结果", "程序输出"),
                     [(name, interactive_head.RESULTS[state], msg) for name in AV_NAMES
                      for state, msg in [items.get(name, ("incomplete", "缺少结果"))]], "")
    item = snapshot["checks"].get("gamepad", {})
    if data := item.get("gamepad"):
        title, _ = interactive_head.check_label("gamepad", item)
        yield f'<section class="head-pad"><h2>SYS-016 {title}明细</h2>'
        yield (f"<p>{_text(item['at'])} · {_text(item['note'])} · {head_gamepad.ENDINGS[data['end']]}<br>"
               f"NX 输入 {data['frames']['nx']} 帧 · RK3588 /joy {data['frames']['rk']} 帧 · "
               f"版本记录 {_text(item['capture_id'][:8])}</p>")
        yield _table(("操作", "主控字段", "NX 输入", "RK3588 /joy", "穿透结果"), head_gamepad.lines(data), "", "head-pad-rows")
        if head_gamepad.is_quick(data):
            yield "<p>快检仅验证 A 键、左摇杆一个方向及两端复位，其他控件未逐项测试。</p>"
        else:
            yield "<p>摇杆显示有符号峰值和回中状态。扳机核对半扣、全扣及松开。未提供的可选键不计入总数。</p>"
        yield "</section>"


def _local_report_only(url):
    raise ValueError("整机报告仅使用内嵌数据")


def export_test_report(store, sn, output_dir, *, file_format="html", generated=None, selected_cases=None, motion_files=None, report_uploader=None):
    if file_format not in ("html", "pdf"):
        raise ValueError("报告格式须为 HTML 或 PDF")
    sn = store.validate_sn(sn)
    if store.free_test or is_free_session(sn):
        raise ValueError("自由测试只保存本地临时结果")
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        identity = store.report_identity(sn) or {}
        from . import factory_deploy_revision as revision
        deploy = revision.describe(revision.current(store, sn))
        from . import interactive_head
        has_head = store.has_interactive_head(sn)
        head = interactive_head.current(store, sn) if has_head and selected_cases is None else None
        rows = store.report_rows(sn)
        if head:
            batch = next((r.get("board_batch") for r in rows if r["row_key"] == "SYS-001/RP002"), None)
            head["wireless"] = interactive_head.main_wireless(store, head, batch)
        for row in rows:
            if row.get("completion_note"):
                row["notes"] = "\n".join(filter(None, (row["notes"], row["completion_note"])))
        check = store.functional_checks(sn)["battery_hot_swap"]
        observations = store.soc_observations(sn)
        segments = store.list_segments(sn)
        board = store.board_snapshot(sn)
        dof = store.model_dof(sn)
        history = _result_history(store.db, sn)
        from .inspection import collect, wireless_records
        preview = selected_cases is None and report_uploader is None and motion_files is None
        inspection = (collect(store.db, sn, rows, legacy=not preview and not has_head)
                      if selected_cases is None or "SYS-001" in selected_cases else None)
        wireless = inspection["measurements"] if inspection else []
        # Historical measurements without a verified RP002 are explicitly local preview only.
        if not inspection and preview and identity.get("source_kind") == "ros2":
            wireless = [dict(item["record"], origin=item["origin"])
                        for item in wireless_records(store.db, sn, identity["robot_id"])]
        if store.model_dof(sn) == 28:
            segments = [s for s in segments if s["test_type"] != "stunt"]
    generated = generated or datetime.now().astimezone()
    if selected_cases is not None:
        rows = [r for r in rows if r["case_code"] in selected_cases]
        if not rows:
            raise ValueError("报告没有所选项目")
        history = [r for r in history if r[0].split("/", 1)[0] in selected_cases]
        segments = [s for s in segments if MOTION_CASE_CODES[s["test_type"]] in selected_cases]
        if "SYS-008" not in selected_cases:
            observations = []
    from .factory_result_summary import motor_detail_issue

    projects = [r for r in rows if r["level"] == "项目"]
    for row in projects:
        if reason := motor_detail_issue(row["row_key"], row.get("actual_result"), row["verdict"]):
            raise ValueError(reason)
    verdicts = _conclusions(projects, rows)
    totals = Counter(verdicts.values())
    applicable = [v for v in verdicts.values() if v != "不适用"]
    status = ("不通过" if "不通过" in applicable else "通过" if applicable and all(v == "通过" for v in applicable)
              else "未完成" if applicable else "不适用")
    simulated = (identity.get("source_kind") == "simulated" or
                 any(r.get("source_kind") == "simulated" for r in [*rows, *segments, *observations]))
    style = (Path(__file__).parent / "data/factory-report-print.css").read_text(encoding="utf-8")
    body_class = "simulated" if simulated else "real"
    parts = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
             f'<title>RP1 整机出厂测试报告 · {_text(sn)}</title><style>{style}</style></head><body class="{body_class}">',
             '<h1>RP1 整机出厂测试报告</h1>',
             f"<p>样品 SN　<b class='sample-id'>{_text(sn)}</b>　　 机器人　{_text(identity.get('robot_id'))}　　 "
             f"机型　RP1 · {_text(rows[0]['model'])}{'＋交互头' if has_head else ''}<br>上位机　{_text(rows[0]['station_id'])}　　 "
             f"编制时间　{_text(generated.isoformat(timespec='seconds'))}</p>"]
    parts.append(f"<p>roboparty_deploy 提交号　{_text(deploy)}</p>")
    if board and (selected_cases is None or "SYS-001" in selected_cases):
        from .factory_board_profile import environment_of
        from .image_compatibility import deploy_summary, status_summary

        image_row = next((c["latest"] for c in board["checks"] if c["id"] == "RP002"), None)
        env = environment_of(image_row)
        if env:
            parts.append(f"<p>RP002 采集时　{_text(status_summary(env))} · {_text(deploy_summary(env, dof))}</p>")
    if report_uploader:
        parts.append(f"<p>报告上传人　{_text(report_uploader)}</p>")
    if simulated:
        parts.append('<p class="alert">模拟数据（simulated）</p>')
    if selected_cases is not None:
        parts.append("<p>本次上传项目　" + _text("、".join(sorted(selected_cases))) + "</p>")
    scope = "所选项目结论" if selected_cases is not None else ("机身测试结论" if head else "测试结论")
    if head:
        review = interactive_head.acceptance(head, head["wireless"])
        overall = interactive_head.combine(interactive_head.body_status(rows), review["status"],
                                           "未完成" if simulated else "通过")
        parts.append(f"<p class='conclusion'><strong>整机最终结论　{overall}</strong></p>")
        parts.append(f"<p><strong>交互头联调　{_text(interactive_head.summary(head))}</strong></p>")
        if review["issues"]:
            parts.append("<p>需处理　" + _text("、".join(review["issues"])) + "</p>")
    parts.append(f'<p class="conclusion"><strong>{scope}　{status}</strong>　'
                 + "　".join(f"{_text(k)} {v} 项" for k, v in totals.items()) + "</p><h2>逐项测试结果</h2>")
    overview = []
    for r in projects:
        verdict = verdicts[r["case_code"]]
        if verdict != r["verdict"]:
            verdict += "（父项填报" + r["verdict"] + "）"
        overview.append((r["category"], r["case_code"], r["test_name"], verdict))
        if r["case_code"] == "SYS-010":
            overview.extend(("", child["source_id"], child["test_name"], child["verdict"])
                            for child in rows if child["case_code"] == "SYS-010" and child["level"] == "子项")
    parts.append(_table(("类别", "编号", "测试项目", "现场结论"), overview, "暂无项目。", "overview"))
    if head:
        parts.append('<section class="interactive-head">')
        parts.extend(_head_section(head))
        parts.append("</section>")
    parts.extend(_chapters(rows, board, verdicts))
    if inspection:
        origin = "独立标准" if inspection["profile"] == "image" else "通用标准"
        parts.append(f"<p>RP002 · {origin} · 无线专项 {_text(inspection['applicability'])} · 同镜像 {len(wireless)} 条</p>")
    if wireless:
        from .factory_test_catalog import WIFI_CASES
        from .inspection import describe
        from .wifi_results import outcome

        def provenance(row):
            if not preview and not has_head:
                return "本机原件 · 本次 RP002"
            source = "本机原件" if row["origin"] == "local" else "机器人摘要"
            if not inspection:
                return source + " · 历史，镜像待核验"
            return source + (" · 本次 RP002" if row["report_id"] == inspection["report_id"] else " · 同镜像历史")

        if preview and inspection and not head:
            latest = {}
            for record in wireless:
                latest.setdefault(record["code"], record)
            parts.append("<h2>无线专项 · 当前结果</h2>")
            parts.append(_table(("编号", "测试内容", "最近实测时间", "结果"),
                                ((code, name, latest[code]["saved"] if code in latest else "—",
                                  outcome(latest[code]) if code in latest else "未关联")
                                 for code, name in WIFI_CASES.items()), ""))
        title = "2.0.5 主控无线 · 历次实测记录" if head else "2.0.5 无线专项 · 实测记录"
        parts.append(f"<h2>{title}</h2>"
                     "<p>网关回包率或热点四段各自回包率 ≥95% 且网络已恢复即通过。时延和吞吐量仅供参考。</p>")
        parts.append(_table(("项目 / 测量编号", "原始时间 / 来源", "收发结论", "实测结果"),
                     ((f"{r['code']} / {r['measurement_id'][:12]}", r["saved"] + "\n" + provenance(r), outcome(r), describe(r))
                      for r in wireless), ""))
    if selected_cases is None or set(selected_cases).intersection(MOTION_CASE_CODES.values()):
        parts.append('<section><h2>运动记录与曲线</h2><p>现场结论按动作分别列出。下列片段按原始类型和记录时间保留历次观测。</p>')
        by_key = {r["row_key"]: r for r in rows}
        action_records = []
        ordered = []
        for kind, (name, key) in _MOTION.items():
            if key not in by_key:
                continue
            row = by_key[key]
            verdict = row["verdict"]
            recorded = sorted((s for s in segments if s["test_type"] == kind),
                              key=lambda s: (s["started_at"], s["segment_id"]))
            detail = "不适用" if verdict == "不适用" else "无片段，数据未知"
            history_label = ""
            if running_not_applicable(row):
                detail = RUNNING_NOT_APPLICABLE_NOTE
                if recorded:
                    detail += "下列为历史片段。"
                    history_label = "历史片段，本轮跑步不适用"
            elif recorded:
                detail = "本轮未测，仅列历史记录" if verdict == "未测试" else "见片段明细"
                if verdict == "未测试":
                    history_label = "历史片段，本轮未测"
            action_records.append((f"{name} / {kind}", verdict, len(recorded), detail))
            ordered.extend((s, history_label) for s in recorded)
        parts.append(_table(("动作 / 原始类型", "现场结论", "本机片段", "统计与曲线"), action_records, ""))
        if not ordered:
            parts.append("<p>本机尚未取回此 SN 的运动片段。</p>")
        for segment, history_label in ordered:
            if history_label:
                parts.append(f"<p><strong>{_text(history_label)}</strong></p>")
            parts.append(_motion(store, segment, motion_files))
        parts.append("</section>")
    if selected_cases is None or "SYS-008" in selected_cases:
        parts.extend(['<section class="battery">', _battery(check, observations), "</section>"])
    parts.extend(['<section class="audit"><h2>结论历史</h2>',
                  _table(("项目 / 来源 ID", "上位机记录时间", "记录类型", "当时结论", "人员 / 账号", "来源或改判原因"),
                         history, "没有已归档的结论变更记录。"), "</section></body></html>"])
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
