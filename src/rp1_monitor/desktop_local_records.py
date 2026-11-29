"""Native local-only summaries with explicit per-SN upload confirmation."""

import getpass
import logging
from collections import Counter
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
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
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .factory_preview import preview_result_csv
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
    def __init__(self, entries, parent=None):
        super().__init__(parent)
        single = len(entries) == 1
        self.setWindowTitle("上传整机测试结果" if single else "逐项核实批量提交")
        layout = QVBoxLayout(self)
        self.entries = entries
        self.case_codes = []
        self.checks, self.robots, self.sources = [], [], []
        if single:
            record, preview = entries[0]
            layout.addWidget(QLabel(f"{record.sn} · {record.model} · {progress(record)}"))
            form = QFormLayout()
            layout.addLayout(form)
            scope = QHBoxLayout()
            scope.addWidget(QLabel("勾选要更新的项目。所选项目的全部子项（含未测试）随项目提交。"))
            scope.addStretch()
            for label, slot in (("全选", self.select_all), ("清空", self.clear_cases)):
                button = QPushButton(label)
                button.clicked.connect(slot)
                scope.addWidget(button)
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
                    "样品 SN",
                    "机型",
                    "进度",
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
                    (r.sn, r.model, progress(r), "、".join(r.failures), p["sha256"])
                    for r, p in entries
                ],
            )
            layout.addWidget(self.list)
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
            check = QCheckBox("已核实且测试已结束")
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
        self.resize(840 if single else 960, 580 if single else 420)
        self.validate()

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

    def validate(self, *_):
        selected = self.selected_cases()
        if len(self.entries) == 1:
            self.selected_count.setText(
                f"已选 {len(selected)} / {len(self.case_codes)} 项。最新报告保留其他项目上次上传的结果。"
            )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            bool(self.entries and self.reason.text().strip())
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
                verified=c.isChecked(),
                completed=c.isChecked(),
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
            ("model", "机型", ["24轴", "28轴"]),
            ("upload_state", "上传状态", STATES),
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
        self.only = QCheckBox("只看需要处理的")
        self.only.toggled.connect(self.refresh_local)
        actions.addWidget(self.only)
        self.status = QLabel("登录后可刷新审核状态")
        for caption, slot in (
            ("刷新", self.refresh),
            ("打开结果页", self.open_result),
            ("导出", self.export),
            ("上传结果", self.submit_one),
            ("批量核实上传", self.batch),
            ("重试证据上传", self.retry_evidence),
            ("在平台中打开", self.open_platform),
            ("修改测试性质", self.set_domain),
        ):
            b = QPushButton(caption)
            b.clicked.connect(slot)
            actions.addWidget(b)
            if slot == self.set_domain:
                self.domain_button = b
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
                "上传状态",
                "审核状态",
                "上传系统 / 账号",
                "最近提交时间",
            ]
        )
        self.grid.itemSelectionChanged.connect(self.selection)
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

    def selected(self):
        return [
            self.data[i.row()]
            for i in self.grid.selectionModel().selectedRows()
            if i.row() < len(self.data)
        ]

    def selection(self):
        chosen = self.selected()
        self.domain_button.setEnabled(len(chosen) == 1 and not chosen[0].locked)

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
            self.submit_rows([row])

    def batch(self):
        self.submit_rows(self.selected())

    def submit_rows(self, rows):
        win = self.window()
        if not rows or not getattr(win, "session", {}).get("can_submit_factory"):
            self.status.setText("请选择记录并登录具备提交权限的平台账号")
            return
        generation = win.session.get("generation")
        dest = self.panel.result_summary.export_directory

        def prepare():
            entries, errors = [], []
            for r in rows:
                try:
                    path = self.panel.store.export_result_summary(r.sn, dest)
                    preview = preview_result_csv(path)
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
                except Exception:
                    incident = new_incident()
                    logging.getLogger("rp1.desktop").exception(
                        "records.batch_preview_failed", extra={"sn": r.sn, "incident": incident}
                    )
                    errors.append(f"{r.sn}：无法冻结结果（诊断编号 {incident}）")
            return entries, errors

        def confirm(result):
            entries, errors = result
            if not entries:
                self.status.setText("\n".join(errors))
                return
            dialog = BatchVerification(entries, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.status.setText("\n".join(errors) or "已取消")
                return
            payloads = dialog.payloads()

            def send():
                messages = list(errors)
                for (r, _), payload in zip(entries, payloads):
                    try:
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
                        detail = getattr(exc, "message", f"提交失败（诊断编号 {incident}）")
                        messages.append(f"{r.sn}：{detail}")
                return {"summary": "\n".join(messages)}

            def finished(value):
                self.status.setText(value["summary"])
                QTimer.singleShot(0, self.refresh_local)

            started = win.request(
                "batch_factory_submit",
                {},
                finished,
                local_operation=send,
            )
            if started is False:
                self.status.setText("平台正忙，待当前任务结束后再上传。")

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
