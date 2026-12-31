"""Native local-only summaries with explicit per-SN upload confirmation."""

import getpass
import logging
import sqlite3
from collections import Counter
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .factory_bridge import (
    REPORT_UPLOADER_LABEL,
    RUNNING_NOT_APPLICABLE_NOTE,
    UPLOADER_HINT,
    BridgeError,
    running_not_applicable,
    unmeasured_motion_child,
    valid_report_uploader,
)
from .factory_duration_policy import valid_standing_review
from .factory_preview import preview_result_csv
from .factory_result_summary import (
    ReportReviewRequired,
    UploadReviewConflict,
    project_factory_reviews,
    submission_verdict_blocker,
)
from .factory_test_catalog import MOTION_CASE_CODES
from .local_records import LocalRecordIndex
from .logging_setup import new_incident
from .upload_ledger import UploadLedger

STATES = {
    "evidence_uploading": "证据未上传完成，可重试",
    "evidence_ready": "证据已上传",
    "unsubmitted": "未上传",
    "queued": "排队中",
    "uploading": "上传中",
    "failed": "上传失败",
    "pending_review": "待审",
    "approved": "已批准",
    "rejected": "已驳回",
    "changed": "本地有更新需重新提交",
}
COLORS = {
    "failed": "#ab2327",
    "rejected": "#ab2327",
    "pending_review": "#a45f00",
    "approved": "#17753a",
    "changed": "#1953ad",
}
MOTION_LABELS = {"standing": "站立", "walking": "行走", "running": "跑步", "stunt": "UFO"}
RUNNING_SCOPE_LABEL = RUNNING_NOT_APPLICABLE_NOTE.removeprefix("跑步").removesuffix("。")


def _running_child(row):
    return (row["case_code"] == "SYS-010" and row["level"] == "子项"
            and row.get("original_check_id", row.get("source_id")) == "running")


def table(headers):
    result = QTableWidget(0, len(headers))
    result.setHorizontalHeaderLabels(headers)
    result.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    result.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    return result


def fill(widget, rows):
    widget.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            widget.setItem(i, j, QTableWidgetItem(str(value or "—")))
    widget.resizeColumnsToContents()


def progress(record):
    return " / ".join(f"{k} {v}" for k, v in record.counts.items() if v)


class BatchVerification(QDialog):
    def __init__(self, entries, parent=None, *, reviewer=""):
        super().__init__(parent)
        single = len(entries) == 1
        self.setWindowTitle("上传整机测试结果" if single else "逐项核实批量提交")
        layout = QVBoxLayout(self)
        self.entries = entries
        self.review_controls = []
        self.running_scope_controls = {}
        self.partial_motion_rows = {}
        self.standing_reasons = {}
        self.unmeasured_motion = {
            p["serial_number"]: child for _, p in entries if (child := unmeasured_motion_child(p.get("rows", ())))
        }
        layout.addWidget(QLabel("核实提交 SYS-001 时附带本次 RP002 的镜像和无线实测指标，不上传无线凭据、网名和地址。"))
        self.case_codes = []
        self.checks, self.robots, self.sources = [], [], []
        if single:
            _, preview = entries[0]
            layout.addWidget(QLabel(f"随结果提交的整机 SN：{preview['serial_number']} · {preview['model']}"))
            form = QFormLayout()
            layout.addLayout(form)
            scope = QHBoxLayout()
            scope.addWidget(QLabel("勾选本次上传范围，待复核项须先确认结论。行走和跑步分别显示实测状态。"))
            scope.addStretch()
            for label, slot in (("全选", self.select_all), ("清空", self.clear_cases)):
                button = QPushButton(label)
                button.clicked.connect(slot)
                scope.addWidget(button)
            if any("RP1-INSPECTION/1 " in r.get("notes","") and "适用 · SYS-014" in r["notes"]
                   and "SYS-014 × 0 · SYS-015 × 0" not in r["notes"] for r in preview["rows"]):
                supplement = QPushButton("仅补交无线复测")
                supplement.setToolTip("连同本次 SYS-001 依据一并提交。平台核对基础自检未变化后只追加无线版本。")
                supplement.clicked.connect(self.select_wireless)
                scope.addWidget(supplement)
            layout.addLayout(scope)
            cases = [project for project in preview["projects"] if project["present"]]
            self.details = table(["上传项目", "本次结论", "实际测试结果"])
            self.details.setRowCount(len(cases))
            for i, case in enumerate(cases):
                rows = [preview["rows"][j] for j in case["row_indices"]]
                parent = next((r for r in rows if r["level"] == "项目"), None)
                verdict = parent["verdict"] if parent else "见子项"
                actual = parent["actual_result"] if parent else ""
                code = case["case_code"]
                if code == "SYS-001":
                    for child in rows:
                        for line in child.get("notes", "").splitlines():
                            if line.startswith("镜像与无线专项 "):
                                actual = line + "　" + actual
                children = len(case["child_indices"])
                label = f"{code}  {case['name']}" + (
                    f"（含 {children} 个子项）" if children else ""
                )
                item = QTableWidgetItem(label)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                tested = any(r["verdict"] not in {"未测试", "不适用"} for r in rows)
                item.setCheckState(Qt.CheckState.Checked if tested else Qt.CheckState.Unchecked)
                self.case_codes.append(code)
                self.details.setItem(i, 0, item)
                self.details.setItem(i, 1, QTableWidgetItem(verdict))
                result = QTableWidgetItem(actual)
                result.setToolTip(actual)
                self.details.setItem(i, 2, result)
            self.details.resizeColumnsToContents()
            self.details.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            layout.addWidget(self.details)
            self.selected_count = QLabel()
            layout.addWidget(self.selected_count)
        else:
            self.list = table(
                [
                    "随结果提交的整机 SN",
                    "机型",
                    "复核前进度",
                    "不通过项目",
                    "冻结 SHA256",
                    "机器人",
                    "来源",
                    "逐项核实",
                ]
            )
            fill(
                self.list,
                [
                    (p["serial_number"], p["model"], progress(r), "、".join(r.failures), p["sha256"])
                    for r, p in entries
                ],
            )
            layout.addWidget(self.list)
        self.motion_label = QLabel("本次上传的逐关节力矩证据")
        self.motion_coverage = QPlainTextEdit()
        self.motion_coverage.setAccessibleName(self.motion_label.text())
        self.motion_coverage.setReadOnly(True)
        self.motion_coverage.setMaximumHeight(150)
        layout.addWidget(self.motion_label)
        layout.addWidget(self.motion_coverage)
        pending_rows = []
        for _, p in entries:
            for row in p.get("rows", ()):
                partial_motion = (row["case_code"] == "SYS-010" and row["level"] == "项目"
                                  and p["serial_number"] in self.unmeasured_motion)
                if partial_motion:
                    if row["verdict"] == "通过":
                        pending_rows.append((p, row, True))
                elif ((row["verdict"] == "待复核" and row["case_code"] != "SYS-013")
                      or (row["verdict"] == "未测试" and _running_child(row))):
                    pending_rows.append((p, row, False))
        short_standing = {}
        for p, row, _ in pending_rows:
            if row["case_code"] == "SYS-009":
                standing = p.get("standing_review_context", {})
                if (standing.get("state") == "sealed" and standing.get("duration_seconds") is not None
                        and not standing.get("duration_satisfied")):
                    short_standing[p["serial_number"]] = standing["duration_seconds"]
        if pending_rows:
            layout.addWidget(QLabel("上传前人工复核 · 按实测结果选择结论，或确认跑步策略不适用。"))
            headers = ["待复核项目", "提交结论", "实际结果与判据"]
            if short_standing:
                headers.append("站立复核理由")
            checks = table(headers)
            self.review_table = checks
            checks.setWordWrap(False)
            checks.setRowCount(len(pending_rows))
            for i, (p, row, partial_motion) in enumerate(pending_rows):
                sn, code = p["serial_number"], row["case_code"]
                label = f"{code} · {row['test_name']}"
                outcome = QComboBox()
                outcome.setAccessibleName(f"{sn} {label} 复核结论")
                outcome.setPlaceholderText("请选择结论")
                running_scope = _running_child(row) and row["verdict"] == "未测试"
                if partial_motion:
                    outcome.addItem("仅提交已测子项，组合项待复核", "待复核")
                    outcome.setToolTip("组合项原为「通过」。确认仅提交已测子项后，组合项保存为「待复核」，原结论留在复核历史中。")
                    self.partial_motion_rows[sn] = (i, outcome)
                elif running_scope:
                    outcome.addItem("保留未测试")
                    outcome.addItem(RUNNING_SCOPE_LABEL, "不适用")
                    outcome.setToolTip("仅在本次确无跑步策略时选择不适用。系统保留人工登记理由。")
                    self.running_scope_controls[sn] = outcome
                else:
                    outcome.addItem("通过", "通过")
                    outcome.addItem("不通过", "不通过")
                if code == "SYS-009":
                    if sn in short_standing:
                        hint = f"实际采集 {short_standing[sn]:.3f} 秒，未达 2 小时。人工判定需填写复核人及理由。"
                        label += f" · {short_standing[sn]:.3f} 秒"
                        reason = QLineEdit()
                        reason.setAccessibleName(f"{sn} 站立复核理由")
                        reason.setPlaceholderText("填写人工判定依据")
                        reason.setMaxLength(1000)
                        self.standing_reasons[sn] = reason
                        checks.setCellWidget(i, 3, reason)
                        reason.textChanged.connect(self.validate)
                    elif not p.get("standing_review_context", {}).get("duration_satisfied"):
                        hint = p.get("standing_review_hint", "通过须有已结束且时长可核对的站立记录。")
                        outcome.model().item(0).setEnabled(False)
                    else:
                        hint = ""
                    if hint:
                        outcome.setToolTip(hint)
                outcome.setCurrentIndex(0 if running_scope else -1)
                actual = row["actual_result"]
                excerpt = (actual[:240].rstrip() + "…") if len(actual) > 240 else actual
                detail = QTableWidgetItem(" ".join(excerpt.splitlines()))
                detail.setToolTip(f"{excerpt}\n\n判据：{row['criterion']}")
                target = QTableWidgetItem(label if single else f"{sn} · {label}")
                target.setToolTip(outcome.toolTip())
                checks.setItem(i, 0, target)
                checks.setCellWidget(i, 1, outcome)
                checks.setItem(i, 2, detail)
                self.review_controls.append((sn, row, outcome))
                outcome.currentIndexChanged.connect(self.validate)
            checks.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            checks.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            checks.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            if short_standing:
                checks.setColumnWidth(3, 255)
            checks.resizeRowsToContents()
            checks.setMinimumHeight(min(150, checks.horizontalHeader().height()
                                        + sum(checks.rowHeight(i) for i in range(len(pending_rows))) + 4))
            layout.addWidget(checks)
            self.reviewer = QLineEdit(reviewer)
            self.reviewer.setMaxLength(100)
            self.reviewer.setAccessibleName("复核人")
            self.reviewer.setPlaceholderText("本人中文姓名" if short_standing else "复核人")
            line = QFormLayout()
            line.addRow("复核人", self.reviewer)
            layout.addLayout(line)
            self.reviewer.textChanged.connect(self.validate)
        self.review_status = QLabel()
        self.review_status.setWordWrap(True)
        layout.addWidget(self.review_status)
        self.motion_scope_notice = QLabel()
        self.motion_scope_notice.setWordWrap(True)
        layout.addWidget(self.motion_scope_notice)
        for i, (r, p) in enumerate(entries):
            robot = QLineEdit(r.robot_id)
            robot.setReadOnly(bool(r.robot_id))
            source = QComboBox()
            for label, value in (("请核实来源", ""), ("实机", "real"), ("模拟", "simulated")):
                source.addItem(label, value)
            known = (
                "simulated"
                if p["simulated_marker"] or r.source_kind == "simulated"
                else ("real" if r.source_kind in {"real", "ros2", "socketcan"} else "")
            )
            source.setCurrentIndex(source.findData(known))
            source.setEnabled(not known)
            check = QCheckBox("已复核本次上传内容，确认测试已结束")
            self.checks.append(check)
            self.robots.append(robot)
            self.sources.append(source)
            if single:
                form.addRow("机器人编号", robot)
                form.addRow("数据来源", source)
                layout.addWidget(check)
            else:
                for j, field in enumerate((robot, source, check), start=5):
                    self.list.setCellWidget(i, j, field)
            check.toggled.connect(self.validate)
            robot.textChanged.connect(self.validate)
            source.currentIndexChanged.connect(self.validate)
        if not single:
            self.list.resizeColumnsToContents()
        self.reason = QLineEdit()
        if single:
            self.reason.setText("提交本次整机测试结果")
            self.reason.setAccessibleName("提交说明")
        else:
            self.reason.setPlaceholderText("统一提交说明（每个 SN 分别保存）")
        layout.addWidget(self.reason)
        self.report_uploader = QLineEdit()
        if valid_report_uploader(reviewer.strip()):
            self.report_uploader.setText(reviewer.strip())
        self.report_uploader.setAccessibleName("报告上传人")
        self.report_uploader.setPlaceholderText("本人中文姓名")
        self.report_uploader.setToolTip(UPLOADER_HINT)
        uploader_form = QFormLayout()
        uploader_form.addRow(REPORT_UPLOADER_LABEL, self.report_uploader)
        layout.addLayout(uploader_form)
        self.report_uploader.textChanged.connect(self.validate)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确认上传")
        self.buttons.rejected.connect(self.reject)
        self.reason.textChanged.connect(self.validate)
        layout.addWidget(self.buttons)
        if single:
            self.details.itemChanged.connect(self.validate)
        self.resize(940 if single else 1000, 760 if pending_rows else (580 if single else 420))
        self.validate()

    def select_wireless(self):
        self.clear_cases()
        self.details.item(self.case_codes.index("SYS-001"), 0).setCheckState(Qt.CheckState.Checked)
        self.reason.setText("仅补交无线复测")
        self.checks[0].setChecked(False)

    def select_all(self):
        self.set_all_cases(Qt.CheckState.Checked)

    def clear_cases(self):
        self.set_all_cases(Qt.CheckState.Unchecked)

    def set_all_cases(self, state):
        self.details.blockSignals(True)
        try:
            for row in range(len(self.case_codes)):
                self.details.item(row, 0).setCheckState(state)
        finally:
            self.details.blockSignals(False)
        self.validate()

    def selected_cases(self):
        return [
            code
            for i, code in enumerate(self.case_codes)
            if self.details.item(i, 0).checkState() == Qt.CheckState.Checked
        ]

    def reviews_for(self, sn):
        return {row["record_id"]: outcome.currentData() for serial, row, outcome in self.review_controls
                if serial == sn and outcome.isEnabled() and outcome.currentData() is not None}

    def standing_review_for(self, sn):
        reason = self.standing_reasons.get(sn)
        if reason is not None and any(
            serial == sn and row["case_code"] == "SYS-009" and outcome.isEnabled() and outcome.currentIndex() >= 0
            for serial, row, outcome in self.review_controls
        ):
            return {"reviewer": self.reviewer.text().strip(), "reason": reason.text().strip()}
        return None

    def _show_motion_coverage(self, selected, single, running_out_of_scope):
        lines = []
        for _, preview in self.entries:
            scope = selected if single else {row["case_code"] for row in preview.get("rows", ())}
            scoped_motion = [kind for kind in MOTION_LABELS if MOTION_CASE_CODES[kind] in scope
                             and (kind != "stunt" or preview["model"] != "28轴")]
            coverage = preview.get("motion_torque_coverage", {})
            prefix = "" if single else f"{preview['serial_number']} · "
            if scoped_motion and (notice := preview.get("motion_recovery_notice")):
                lines.append(prefix + notice)
            for kind in scoped_motion:
                label = f"{prefix}{MOTION_CASE_CODES[kind]} {MOTION_LABELS[kind]}"
                if kind == "running" and preview["serial_number"] in running_out_of_scope:
                    lines.append(f"{label} · {RUNNING_SCOPE_LABEL}。")
                    continue
                segments = coverage.get(kind, ())
                if not segments:
                    lines.append(f"{label} · 无可用于本次上传的运动片段，力矩覆盖未知。")
                    continue
                for segment in segments:
                    lines.append(f"{label} · 片段 {segment['segment_id']} · {segment['started_at']} 至 {segment['ended_at']}")
                    if error := segment.get("error"):
                        lines.append(f"  {error}")
                        continue
                    expected = segment["expected_axes"]
                    missing, unknown = segment["missing_axes"], segment["unknown_axes"]
                    lines.append(f"  有效力矩覆盖 {expected - len(missing) - len(unknown)}/{expected} 轴。仅统计 effort 通道，单位待核。")
                    for title, axes in (("整段无有效值", missing), ("无力矩通道", unknown),
                                        ("部分采样缺失", segment["partial_axes"])):
                        if axes:
                            lines.append(f"  {title} · " + "、".join(f"J{axis:02d}" for axis in axes))
        value = "\n".join(lines)
        if value != self.motion_coverage.toPlainText():
            self.motion_coverage.setPlainText(value)
        self.motion_label.setVisible(bool(value))
        self.motion_coverage.setVisible(bool(value))

    def validate(self, *_):
        if len(self.entries) == 1 and self.reason.text().strip() == "仅补交无线复测" and self.selected_cases() != ["SYS-001"]:
            self.reason.setText("提交本次整机测试结果")
        selected = self.selected_cases()
        single = len(self.entries) == 1
        for sn, row, outcome in self.review_controls:
            included = not single or row["case_code"] in selected
            outcome.setEnabled(included)
            if row["case_code"] == "SYS-009" and sn in self.standing_reasons:
                self.standing_reasons[sn].setEnabled(included)
            if not included:
                with QSignalBlocker(outcome):
                    outcome.setCurrentIndex(0 if outcome is self.running_scope_controls.get(sn) else -1)
        for sn, (index, outcome) in self.partial_motion_rows.items():
            running = self.running_scope_controls.get(sn)
            out_of_scope = running is not None and running.currentData() == "不适用"
            self.review_table.setRowHidden(index, out_of_scope)
            if out_of_scope:
                outcome.setEnabled(False)
                with QSignalBlocker(outcome):
                    outcome.setCurrentIndex(-1)
        issues = []
        omissions = []
        running_out_of_scope = set()
        for _, p in self.entries:
            sn = p["serial_number"]
            reviews = self.reviews_for(sn)
            projected = project_factory_reviews(p.get("rows", ()), reviews)
            running = next((r for r in projected if _running_child(r)), None)
            motion_included = not single or "SYS-010" in selected
            if motion_included and running and running_not_applicable(running):
                running_out_of_scope.add(sn)
            missing_motion = self.unmeasured_motion.get(sn) if motion_included and sn not in running_out_of_scope else None
            prefix = "" if single else f"{sn} · "
            if sn in running_out_of_scope:
                omissions.append(f"{prefix}SYS-010 {RUNNING_NOT_APPLICABLE_NOTE}")
            elif missing_motion:
                omissions.append(f"{prefix}SYS-010 仅提交已测子项的人工结论，{MOTION_LABELS[missing_motion]}保留「未测试」。")
            rows = [r for r in p.get("rows", ()) if not single or r["case_code"] in selected]
            if issue := submission_verdict_blocker(rows, reviews):
                issues.append(f"{p['serial_number']} · {issue}")
            if single:
                with QSignalBlocker(self.details):
                    for row in projected:
                        if row["level"] == "项目":
                            index = self.case_codes.index(row["case_code"])
                            item = self.details.item(index, 1)
                            status = row["verdict"]
                            if row["case_code"] == "SYS-010" and missing_motion and status == "待复核":
                                status = "部分完成"
                            item.setText(status)
                            if row["case_code"] == "SYS-010":
                                result = self.details.item(index, 2)
                                if sn in running_out_of_scope:
                                    walking = next((r for r in projected if r["level"] == "子项"
                                                    and r["case_code"] == "SYS-010" and not _running_child(r)), None)
                                    result.setText(f"行走 {walking['verdict'] if walking else '未知'} · 跑步{RUNNING_SCOPE_LABEL}")
                                else:
                                    result.setText(row["actual_result"])
            if reviews and not self.reviewer.text().strip():
                issues.append("请填写复核人。")
            if standing := self.standing_review_for(p["serial_number"]):
                if not valid_report_uploader(standing["reviewer"]):
                    issues.append(f"{p['serial_number']} · 短时站立复核人须填写本人中文姓名。")
                elif not valid_standing_review(standing["reviewer"], standing["reason"]):
                    issues.append(f"{p['serial_number']} · 请填写实际采集不足 2 小时的人工复核理由。")
        self._show_motion_coverage(selected, single, running_out_of_scope)
        uploader = self.report_uploader.text().strip()
        if not valid_report_uploader(uploader):
            issues.append(UPLOADER_HINT)
        elif len(f"报告上传人：{uploader}；{self.reason.text().strip()}") > 300:
            issues.append("请缩短提交说明，上传人和说明合计最多 300 字。")
        self.review_status.setText(issues[0] if issues else "")
        self.review_status.setToolTip("\n".join(issues))
        self.review_status.setVisible(bool(issues))
        self.motion_scope_notice.setText("\n".join(omissions))
        self.motion_scope_notice.setVisible(bool(omissions))
        if single:
            self.selected_count.setText(
                f"已选 {len(selected)} / {len(self.case_codes)} 项。最新报告保留其他项目上次上传的结果。"
            )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            bool(self.entries and self.reason.text().strip())
            and not issues
            and (len(self.entries) != 1 or bool(selected))
            and all(
                c.isChecked() and r.text().strip() and s.currentData()
                for c, r, s in zip(self.checks, self.robots, self.sources)
            )
        )

    def payloads(self):
        if not self.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled():
            return []
        return [
            dict(
                path=p["path"],
                source_id=p["source_id"],
                robot_id=r.text().strip(),
                source_kind=s.currentData(),
                expected_sha256=p["sha256"],
                reason=self.reason.text().strip(),
                report_uploader=self.report_uploader.text().strip(),
                verified=c.isChecked(),
                completed=c.isChecked(),
                freeze_local_evidence=True,
                **(
                    {"selected_cases": self.selected_cases()}
                    if len(self.entries) == 1 and len(self.selected_cases()) < len(self.case_codes)
                    else {}
                ),
            )
            for (_, p), r, s, c in zip(self.entries, self.robots, self.sources, self.checks)
        ]


class LocalRecordsPage(QTabWidget):
    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.index = None
        self.data = []
        self.research = []
        local = QWidget()
        layout = QVBoxLayout(local)
        self.filters = {}
        selectors = QHBoxLayout()
        for key, hint in (
            ("sn", "SN 关键字"),
            ("from", "起始 YYYY-MM-DD"),
            ("to", "结束 YYYY-MM-DD"),
        ):
            w = QLineEdit()
            w.setPlaceholderText(hint)
            selectors.addWidget(w)
            self.filters[key] = w
            w.editingFinished.connect(self.refresh_local)
        for key, caption, values in (
            ("system", "测试性质", ["MFG", "RD"]),
            ("model", "机型", ["24轴", "28轴", "28轴＋交互头"]),
            ("upload_state", "单独归档状态", STATES),
            ("review_state", "审核状态", ["pending_review", "approved", "rejected"]),
        ):
            w = QComboBox()
            w.addItem(caption, "")
            for value in values:
                w.addItem(STATES.get(value, value), value)
            self.filters[key] = w
            w.currentIndexChanged.connect(self.refresh_local)
            selectors.addWidget(w)
        layout.addLayout(selectors)
        actions = QHBoxLayout()
        self.legacy_upload_buttons = []
        self.only = QCheckBox("只看需要处理的")
        self.only.toggled.connect(self.refresh_local)
        actions.addWidget(self.only)
        self.status = QLabel("登录后可刷新审核状态")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        for caption, slot in (
            ("刷新", self.refresh),
            ("修改结论", self.open_result),
            ("导出", self.export),
            ("保存并上传", self.submit_one),
            ("批量核实上传", self.batch),
            ("重试证据上传", self.retry_evidence),
            ("在平台中打开", self.open_platform),
            ("修改测试性质", self.set_domain),
        ):
            b = QPushButton(caption)
            if slot != self.submit_one:
                b.setObjectName("secondary")
            b.clicked.connect(slot)
            actions.addWidget(b)
            if slot in (self.submit_one, self.batch):
                self.legacy_upload_buttons.append(b)
            if slot == self.set_domain:
                self.domain_button = b
            elif slot == self.retry_evidence:
                self.retry_button = b
        layout.addLayout(actions)
        self.grid = table(
            [
                "SN",
                "机型",
                "测试性质",
                "机器人编号",
                "最近测试时间",
                "项目进度",
                "本地已编辑",
                "最近导出",
                "单独归档状态",
                "审核状态",
                "上传系统 / 账号",
                "最近提交时间",
            ]
        )
        self.grid.itemSelectionChanged.connect(self.selection)
        self.grid.horizontalHeaderItem(8).setToolTip("仅指按项目上传的归档。整机台账同步及飞书回执单独显示。")
        self.grid.cellDoubleClicked.connect(lambda *_: self.open_result())
        # Keep identity, progress and delivery visible even on a narrow workbench.
        header = self.grid.horizontalHeader()
        for target, column in enumerate((0, 3, 5, 8, 9)):
            header.moveSection(header.visualIndex(column), target)
        layout.addWidget(self.grid)
        layout.addWidget(self.status)
        self.addTab(local, "整机结果")
        research = QWidget()
        vbox = QVBoxLayout(research)
        self.pg = table(["记录", "机器人", "来源", "开始", "结束", "原始点"])
        self.pg_read = QPushButton("读取本机已结束监控记录")
        self.pg_read.clicked.connect(self.load_research)
        self.pg_upload = QPushButton("核实并上传所选研发记录")
        self.pg_upload.clicked.connect(self.submit_research)
        for w in (self.pg_read, self.pg, self.pg_upload):
            vbox.addWidget(w)
        self.addTab(research, "监控记录（研发）")
        self.timer = QTimer(self)
        self.timer.setInterval(300000)
        self.timer.timeout.connect(self.refresh_reviews)
        self.timer.start()
        self.selection()

    def use_unified_submission(self):
        for button in self.legacy_upload_buttons:
            button.hide()
            button.setEnabled(False)
        self.grid.horizontalHeaderItem(8).setText("旧版归档状态")
        self.grid.horizontalHeaderItem(9).setText("旧版审核状态")
        self.grid.horizontalHeaderItem(8).setToolTip("统一提交的报告和质检进度请在「同步台账」后查看。")
        self.filters["upload_state"].setItemText(0, "旧版归档状态")
        self.filters["review_state"].setItemText(0, "旧版审核状态")

    def selected(self):
        return [
            self.data[i.row()]
            for i in self.grid.selectionModel().selectedRows()
            if i.row() < len(self.data)
        ]

    def selection(self):
        chosen = self.selected()
        self.domain_button.setEnabled(len(chosen) == 1 and not chosen[0].locked)
        ready = len(chosen) == 1 and chosen[0].upload_system == "MFG" and bool(chosen[0].platform_link)
        self.retry_button.setEnabled(ready)
        self.retry_button.setToolTip("补传所选归档的证据" if ready else "请先选择已有质检归档回执的记录。")

    def session_changed(self):
        win = self.window()
        session = getattr(win, "session", {})
        self.pg_upload.setVisible(
            bool(
                session.get("can_submit_research")
                and (session.get("user") or {}).get("system", "RD") == "RD"
            )
        )
        if not session.get("authenticated"):
            self.status.setText("登录后可刷新审核状态")

    def showEvent(self, event):
        super().showEvent(event)
        self.session_changed()
        QTimer.singleShot(0, self.refresh_local)

    def refresh(self):
        self.refresh_local()
        self.refresh_reviews(backfill=True)

    def refresh_reviews(self, *, backfill=False):
        win = self.window()
        if (
            getattr(win, "session", {}).get("authenticated")
            and getattr(win, "platform_worker", None) is None
        ):
            win.request(
                "local_reviews",
                {"backfill": backfill},
                lambda _: QTimer.singleShot(0, self.refresh_local),
            )
        else:
            self.session_changed()

    def refresh_local(self, *_):
        if self.panel.result_summary.busy and self.isVisible():
            self.status.setText("正在保存，完成后自动刷新本机历史。")
            return
        filters = {
            k: (v.currentData() if isinstance(v, QComboBox) else v.text().strip())
            for k, v in self.filters.items()
        }
        filters["attention"] = self.only.isChecked()

        def load():
            if self.index is None:
                self.index = LocalRecordIndex(
                    self.panel.store, UploadLedger(self.panel.store.directory)
                )
            self.index.refresh()
            return self.index.list(filters)

        self.panel._job(load, self.loaded)

    def loaded(self, rows):
        self.data = rows
        fill(
            self.grid,
            [
                (
                    r.sn,
                    r.model,
                    r.system + (" 🔒" if r.locked else ""),
                    (r.robot_id or "未知")
                    + (" · simulated（模拟）" if r.source_kind == "simulated" else ""),
                    r.last_tested_at,
                    progress(r),
                    "是" if r.edited else "否",
                    r.last_export.get("at", ""),
                    STATES.get(r.upload_state),
                    STATES.get(r.review_state),
                    " / ".join(filter(None, (r.upload_system, r.account))),
                    r.last_submitted_at,
                )
                for r in rows
            ],
        )
        for i, r in enumerate(rows):
            self.grid.item(i, 7).setToolTip(
                "最近导出 SHA256：" + r.last_export.get("sha256", "尚未导出")
            )
            scope = getattr(r, "selected_cases", None)
            if scope:
                self.grid.item(i, 8).setText(
                    f"{STATES.get(r.upload_state, r.upload_state)} · 最近选传 {len(scope)} 项"
                )
            self.grid.item(i, 8).setToolTip(
                ("最近上传项目：" + "、".join(scope) + "\n" if scope else "")
                + "本机整份结果 SHA256："
                + r.current_csv_sha256
            )
            self.grid.item(i, 9).setToolTip(
                " · ".join(filter(None, (r.reviewer, r.review_comment)))
            )
            for j, state in (
                (8, r.upload_state),
                (9, r.review_state),
                (
                    5,
                    "failed"
                    if r.counts.get("不通过")
                    else "pending_review"
                    if r.counts.get("待复核")
                    else "",
                ),
            ):
                if state in COLORS:
                    self.grid.item(i, j).setForeground(QColor(COLORS[state]))
        self.selection()

    def single(self):
        selected = self.selected()
        if len(selected) == 1:
            return selected[0]
        self.status.setText("请先选择一条 SN 记录")

    def retry_evidence(self):
        if row := self.single():

            def finished(value):
                self.status.setText(value.get("message") or "证据已上传")
                QTimer.singleShot(0, self.refresh_local)

            self.window().request("retry_evidence", {"sn": row.sn}, finished)

    def open_result(self):
        if r := self.single():
            self.panel.activate_sn(r.sn)
            self.panel.work_tabs.setCurrentIndex(2)

    def open_platform(self):
        if (r := self.single()) and r.platform_link:
            QDesktopServices.openUrl(QUrl(r.platform_link))

    def export(self):
        if r := self.single():
            dest = self.panel.result_summary.export_directory

            def operation():
                csv = self.panel.store.export_result_summary(r.sn, dest)
                pdf = self.panel.store.export_test_report(r.sn, dest, file_format="pdf")
                return f"{csv}\n{csv}.trace.json\n{pdf}"

            self.panel._job(operation, self.status.setText, after_success=self.refresh_local)

    def set_domain(self):
        if not (r := self.single()) or r.locked:
            return
        value, ok = QInputDialog.getItem(
            self, "修改测试性质", r.sn, ["MFG", "RD"], int(r.system == "RD"), False
        )
        if ok:
            self.panel._job(
                lambda: self.panel.store.set_sn_domain(
                    r.sn, value, "local-os:" + getpass.getuser()
                ),
                lambda _: None,
                after_success=self.refresh_local,
            )

    def submit_one(self):
        if row := self.single():
            if self.panel.result_summary.pending_count(row.sn):
                self.open_result()
                if self.panel.result_summary.sn == row.sn:
                    self.submit_current()
                return
            self.submit_rows([row])

    def submit_current(self):
        """Use the active sample, independent of the history table's selection and filters."""
        summary = self.panel.result_summary
        sn = summary.sn
        if not sn or self.panel.busy or summary.busy or self.panel.closing:
            return
        win = self.window()
        session = getattr(win, "session", {})
        generation = session.get("generation")

        def saved():
            if self.panel.sn != sn or summary.sn != sn or summary.pending_count(sn):
                summary.notice.setText("样品或草稿已变化，请重新核对后上传。")
                return
            current = getattr(win, "session", {})
            if not current.get("can_submit_factory") or current.get("system") == "RD":
                summary.notice.setText("本机修改已保存。请登录有上传权限的量产账号后重试。")
                if hasattr(win, "open_account"):
                    win.open_account()
                return
            if generation != current.get("generation"):
                summary.notice.setText("登录账号已变化，请重新核对后上传。")
                return
            self.submit_rows([], current_sn=sn)

        summary.save_then(saved)

    def batch(self):
        self.submit_rows(self.selected())

    def submit_rows(self, rows, *, current_sn=None):
        win = self.window()
        if getattr(win, "_ledger_summary", None):
            self.status.setText("请双击打开样品，在「结果与提交」中提交整机报告。")
            return
        if (not rows and not current_sn) or not getattr(win, "session", {}).get("can_submit_factory"):
            self.status.setText("请选择记录并登录具备提交权限的平台账号")
            return
        summary = self.panel.result_summary

        def notify(message):
            self.status.setText(message)
            if current_sn and current_sn == summary.sn:
                summary.notice.setText(message)

        if summary.busy and any(r.sn == summary.sn for r in rows):
            self.status.setText("所选记录正在保存，请在保存完成后上传。")
            return
        pending = [f"{r.sn}（{n} 项）" for r in rows if (n := summary.pending_count(r.sn))]
        if pending:
            choice = QMessageBox(self)
            choice.setWindowTitle("所选记录有未保存的复核")
            choice.setText("以下整机有复核草稿：" + "、".join(pending) + "。上传将使用已保存的最终结论。")
            back = choice.addButton("返回核对", QMessageBox.ButtonRole.RejectRole)
            saved = choice.addButton("继续使用已保存版", QMessageBox.ButtonRole.AcceptRole)
            choice.setDefaultButton(back)
            choice.exec()
            if choice.clickedButton() != saved:
                self.status.setText("请到「结果与提交」保存修改后再上传。")
                return
        generation = win.session.get("generation")
        dest = self.panel.result_summary.export_directory
        _, connection = self.panel.robot_results._connection()

        def prepare():
            from .factory_motion_report import motion_torque_coverage
            from .factory_result_summary import standing_review_context
            from .robot_result_sync import recover_motion_segments

            store = self.panel.store
            entries, errors = [], []
            selected = rows
            if current_sn:
                index = LocalRecordIndex(store, UploadLedger(store.directory))
                index.refresh()
                selected = [record for record in index.list({"sn": current_sn}) if record.sn == current_sn]
                if len(selected) != 1:
                    return [], [f"{current_sn} 尚无可上传的本机记录，请核对 SN 和已保存项目。"]
            for r in selected:
                stage = "核对机器人与运动记录"
                try:
                    recovery_notice = ""
                    if connection and store.sn_identity(r.sn) == {
                        "robot_id": connection["robot_id"], "source_kind": "ros2",
                    }:
                        try:
                            recover_motion_segments(store, r.sn, connection["relay_url"], connection["robot_id"])
                        except (OSError, ValueError, sqlite3.Error):
                            incident = new_incident()
                            logging.getLogger("rp1.desktop").exception(
                                "records.motion_recovery_incomplete", extra={"sn": r.sn, "incident": incident}
                            )
                            recovery_notice = f"未能取回全部运动片段，以下显示本机已归档的证据（诊断编号 {incident}）。"
                    with store.lock:
                        stage = "生成本地结果 CSV"
                        path = store.export_result_summary(r.sn, dest)
                        stage = "校验上传 CSV"
                        preview = preview_result_csv(path)
                        stage = "核对运动力矩记录"
                        preview["motion_torque_coverage"] = motion_torque_coverage(store, r.sn)
                    stage = "核对样品与项目"
                    preview["motion_recovery_notice"] = recovery_notice
                    if preview["serial_number"] != r.sn:
                        raise ValueError("结果文件中的整机 SN 与所选记录不一致")
                    if any(row["case_code"] == "SYS-009" and row["verdict"] == "待复核" for row in preview["rows"]):
                        try:
                            preview["standing_review_context"] = standing_review_context(store, r.sn)
                        except (OSError, ValueError, KeyError, sqlite3.Error):
                            incident = new_incident()
                            logging.getLogger("rp1.desktop").exception("records.standing_duration_unavailable",
                                extra={"sn": r.sn, "incident": incident})
                            preview["standing_review_hint"] = f"站立时长未能读取，请核对原始记录（诊断编号 {incident}）。"
                    projects = [row for row in preview["rows"] if row["level"] == "项目"]
                    counts = dict(Counter(row["verdict"] for row in projects))
                    frozen = replace(
                        r,
                        model=preview["model"],
                        counts=counts,
                        failures=[
                            row["case_code"] for row in projects if row["verdict"] == "不通过"
                        ],
                    )
                    entries.append((frozen, preview))
                except Exception as exc:
                    incident = getattr(exc, "incident", None) or new_incident()
                    code = exc.code if isinstance(exc, BridgeError) else ""
                    logging.getLogger("rp1.desktop").exception(
                        "records.batch_preview_failed", extra={"sn": r.sn, "incident": incident, "code": code, "detail": stage}
                    )
                    if code == "invalid_source_id":
                        hint = "请在「结果与提交」的「人员与设置」中核对上位机编号，保存后重试。"
                    elif isinstance(exc, BridgeError):
                        from .platform_client import NativePlatformError

                        hint = getattr(exc, "message", None) or NativePlatformError(code).message
                    elif isinstance(exc, OSError):
                        hint = "请检查本机目录权限和磁盘空间。"
                    else:
                        hint = "本机记录已保留，请核对诊断日志。"
                    errors.append(f"{r.sn} · 未上传 · {stage}失败。{hint}（诊断编号 {incident}）")
            return entries, errors

        def confirm(result):
            entries, errors = result
            if not entries:
                notify("\n".join(errors))
                return
            if (generation != win.session.get("generation") or not win.session.get("can_submit_factory")
                    or current_sn and (current_sn != summary.sn or summary.pending_count(current_sn))):
                notify("账号、样品或修改已变化，请重新核对后上传。")
                return
            user = win.session.get("user") or {}
            dialog = BatchVerification(entries, self, reviewer=user.get("display_name") or user.get("name") or user.get("username") or "")
            try:
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    notify("\n".join(errors) or ("修改已保存，已取消上传。" if current_sn else "已取消"))
                    return
                payloads = dialog.payloads()
                reviews = {r.sn: selected for r, _ in entries if (selected := dialog.reviews_for(r.sn))}
                reviewer = dialog.reviewer.text().strip() if reviews else ""
                standing_reviews = {sn: review for sn in reviews if (review := dialog.standing_review_for(sn))}
            finally:
                dialog.deleteLater()

            if (generation != win.session.get("generation") or not win.session.get("can_submit_factory")
                    or current_sn and (current_sn != summary.sn or summary.pending_count(current_sn))):
                notify("账号、样品或修改已变化，本次未提交。请重新核对。")
                return

            def send():
                messages = list(errors)
                failed = bool(errors)
                for (r, original), payload in zip(entries, payloads):
                    reviewed_path = None
                    try:
                        if r.sn in reviews:
                            reviewed_path = self.panel.store.export_result_summary(r.sn, dest,
                                reviews=reviews[r.sn], reviewer=reviewer, expected_sha256=original["sha256"],
                                **({"standing_review": standing_reviews[r.sn]} if r.sn in standing_reviews else {}))
                            updated = preview_result_csv(reviewed_path)
                            payload = dict(payload, path=updated["path"], expected_sha256=updated["sha256"])
                        result = win.platform_service.operation(
                            "factory_submit", dict(payload, session_generation=generation)
                        )
                        receipt = result.get("receipt") or {}
                        if receipt.get("id"):
                            message = f"平台已接收 · 归档 {receipt['id']}"
                            if result.get("evidence_status") == "evidence_uploading":
                                message += " · 证据待补传"
                        else:
                            message = "已进入本机待传队列，等待平台回执"
                        scope = "、".join(payload.get("selected_cases", [])) or "全部项目"
                        messages.append(f"{payload['robot_id']} · {r.sn} · {scope}：{message}")
                    except Exception as exc:
                        incident = getattr(exc, "incident", None) or new_incident()
                        logging.getLogger("rp1.platform").exception(
                            "records.batch_submit_failed", extra={"sn": r.sn, "incident": incident}
                        )
                        failed = True
                        if isinstance(exc, (ReportReviewRequired, UploadReviewConflict)):
                            detail = f"{exc}（诊断编号 {incident}）"
                        else:
                            detail = getattr(exc, "message", f"提交失败（诊断编号 {incident}）")
                        if reviewed_path:
                            detail = "本机复核已保存。" + detail
                        messages.append(f"{r.sn}：{detail}")
                return {"summary": "\n".join(messages), "failed": failed}

            def finished(value):
                if self.panel.sn in reviews:
                    self.panel.refresh_local()
                notify(value["summary"])
                if value["failed"]:
                    notice = QMessageBox(QMessageBox.Icon.Warning, "上传结果需要处理", value["summary"],
                                         QMessageBox.StandardButton.Ok, self)
                    notice.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
                    notice.open()
                QTimer.singleShot(0, self.refresh_local)

            started = win.request(
                "batch_factory_submit",
                {},
                finished,
                local_operation=send,
            )
            if started is False:
                notify("平台正忙，待当前任务结束后再上传。")
            elif current_sn:
                summary.notice.setText(f"{current_sn} 已保存，正在上传…")

        notify("正在核对运动片段并准备上传复核…")
        self.panel._job(prepare, confirm)

    def load_research(self):
        from .recording_export import ResearchRecordingExporter

        win = self.window()
        config = win.pg_file.text().strip() if hasattr(win, "pg_file") else ""
        if not config or not Path(config).is_file():
            self.status.setText("请先配置本机监控记录库")
            return

        def load():
            exporter = ResearchRecordingExporter(self.panel.store.directory / "research-exports")
            return exporter.recordings(config)

        def loaded(rows):
            self.research = rows
            fill(
                self.pg,
                [
                    (
                        r.get("run_number") or r["recording_id"],
                        r["robot_id"],
                        r["source_kind"],
                        r["started_at"],
                        r["ended_at"],
                        r["sample_count"],
                    )
                    for r in rows
                ],
            )

        self.panel._job(load, loaded)

    def submit_research(self):
        win = self.window()
        if self.pg.currentRow() < 0 or not self.pg_upload.isVisible():
            return
        win.select_domain("RESEARCH")
        win.workspace_tabs.setCurrentIndex(0)
        win._records_loaded({"items": self.research})
        win.research_record.setCurrentIndex(self.pg.currentRow() + 1)
