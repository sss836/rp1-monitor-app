"""Editable current factory summary, using only the local factory store."""

from copy import deepcopy
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .factory_duration_policy import STANDING_MINIMUM_SECONDS, valid_standing_review
from .factory_result_summary import motor_detail_issue

VERDICTS = ("未测试", "通过", "不通过", "待复核", "中断", "不适用")
COMPLETED_NOTE = "人员确认本项现场测试已完成。"
EDITABLE_FIELDS = (
    "test_name", "started_at", "ended_at", "operator", "actual_result", "criterion",
    "criterion_source", "verdict", "evidence", "notes",
)
_JOBS = set()


class _SummaryJob(QThread):
    completed = Signal(object)
    failed = Signal(object)
    persisted = Signal(str, str, bool)

    def __init__(self, operation):
        # Unparented and retained until finished: closing a page never destroys a running job.
        super().__init__()
        self.operation = operation

    def run(self):
        try:
            self.completed.emit(self.operation(self.persisted.emit))
        except Exception as exc:
            self.failed.emit(exc)


def _label(text=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return widget


class ResultSummaryPanel(QWidget):
    """The current edited report is separate from immutable source files/history.

    ``set_sn`` and ``refresh`` only read local data. Unsubmitted edits are retained
    separately for each SN; refresh overlays them without replacing their source token.
    The host should disable its SN selector while ``busy_changed`` is true and retry
    closing after ``shutdown()`` returns false, allowing an in-flight save to finish.
    """

    saved = Signal()
    results_changed = Signal(str)
    exported = Signal(str)
    busy_changed = Signal(bool)

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.sn = ""
        self.busy = False
        self.closing = False
        self._job = None
        self._loading = False
        self._rows = []
        self._visible_rows = []
        self._drafts = {}
        self._review_error = None
        self._selected_key = None
        self.sync_button = None
        self._platform_idle = True
        self._ledger_verdicts = {}
        self._conflicts = {}
        self.revision = 0
        self.export_directory = Path(store.directory) / "reports"
        self.last_export = ""
        self._station_saved = str(store.report_settings().get("station_id", ""))

        layout = QVBoxLayout(self)
        self.actions = QHBoxLayout()
        self.sn_label = _label("请先选择样品 SN")
        self.actions.addWidget(self.sn_label, 1)
        self.save_button = QPushButton("保存修改")
        self.save_button.clicked.connect(self.save)
        self.actions.addWidget(self.save_button)
        layout.addLayout(self.actions)
        self.notice = _label("选择项目修改结论。可一次保存多项，原始记录和改判历史都会保留。")
        self.notice.setAccessibleName("汇总保存与导出状态")
        layout.addWidget(self.notice)
        self.head_summary = _label()
        self.head_summary.setAccessibleName("交互头本机联调记录")
        self.head_summary.hide()
        layout.addWidget(self.head_summary)
        station = QHBoxLayout()
        station.addWidget(QLabel("上位机编号（选填）"))
        self.station_edit = QComboBox()
        self.station_edit.setEditable(True)
        self.station_edit.addItems(["PC-01", "PC-02", "PC-03"])
        self.station_edit.setCurrentText(self._station_saved)
        self.station_edit.lineEdit().setPlaceholderText("自动使用本机标识")
        self.station_edit.setMinimumWidth(100)
        self.station_edit.setAccessibleName("上位机编号")
        self.station_edit.currentTextChanged.connect(self._update_actions)
        station.addWidget(self.station_edit)
        self.station_save_button = QPushButton("保存编号")
        self.station_save_button.clicked.connect(self.save_station)
        station.addWidget(self.station_save_button)
        station.addStretch()
        self.options = QWidget()
        options = QVBoxLayout(self.options)
        options.setContentsMargins(0, 0, 0, 0)
        options.addLayout(station)

        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("统一填写测试人员"))
        self.operator_edit = QLineEdit()
        self.operator_edit.setAccessibleName("统一填写测试人员")
        toolbar.addWidget(self.operator_edit, 1)
        self.apply_operator_button = QPushButton("应用到已测 / 已编辑项")
        self.apply_operator_button.clicked.connect(self.apply_operator)
        self.apply_operator_button.setToolTip("仅应用到已有测试结论或人工编辑的行；不为未测试项目补填人员。")
        toolbar.addWidget(self.apply_operator_button)
        self.refresh_button = QPushButton("刷新本地结果")
        self.refresh_button.setToolTip("重新读取本地结果，保留各SN尚未保存的编辑。")
        self.refresh_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.refresh_button)
        self.show_children = QCheckBox("显示子项")
        self.show_children.setToolTip("展开17项基础自检及行走 / 跑步原始子项；隐藏不会丢弃修改。")
        self.show_children.toggled.connect(self._render_rows)
        options.addLayout(toolbar)
        layout.addWidget(self.options)
        self.options.hide()
        self.source_notice = _label()
        self.source_notice.setAccessibleName("结果汇总数据来源提示")
        layout.addWidget(self.source_notice)

        review = QHBoxLayout()
        self.review_label = QLabel("所选行的最终结论")
        review.addWidget(self.review_label)
        verdict = QComboBox()
        verdict.setAccessibleName("所选行的最终结论")
        verdict.currentTextChanged.connect(lambda value: self._edit_field("verdict", value))
        self.fields = {"verdict": verdict}
        review.addWidget(verdict)
        self.hand_verdict_label = _label("")
        review.addWidget(self.hand_verdict_label)
        self.mark_tested_button = QPushButton("标记已测待复核")
        self.mark_tested_button.setToolTip("登记本项已在现场做完，保留待复核结论。点击保存后生效。")
        self.mark_tested_button.clicked.connect(self.mark_tested)
        review.addWidget(self.mark_tested_button)
        self.save_row_button = QPushButton("仅保存本项")
        self.save_row_button.clicked.connect(self.save_selected)
        review.addWidget(self.save_row_button)
        review.addStretch()
        self.options_button = options_button = QPushButton("人员与设置")
        options_button.setCheckable(True)
        options_button.toggled.connect(self.options.setVisible)
        review.addWidget(options_button)
        review.addWidget(self.show_children)
        layout.addLayout(review)
        self.reason_edit = QLineEdit()
        self.reason_edit.setMaxLength(2000)
        self.reason_edit.setPlaceholderText("改判原因（必填） · 填写复测或更正依据，然后点保存或上传")
        self.reason_edit.setAccessibleName("本项改判原因")
        self.reason_edit.textChanged.connect(self._reason_changed)
        layout.addWidget(self.reason_edit)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["编号 / 来源ID", "测试项目", "是否通过", "人工编辑", "数据来源"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column in (0, 2, 3, 4):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().hide()
        self.table.setAccessibleName("整机结果汇总项目")
        self.table.currentCellChanged.connect(self._selection_changed)
        splitter.addWidget(self.table)

        self.editor = QScrollArea()
        self.editor.setWidgetResizable(True)
        body = QWidget()
        form = QFormLayout(body)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.identity_label = _label("请先打开整机SN，再选择项目。")
        form.addRow(self.identity_label)
        self.soc_summary = _label()
        self.soc_summary.setAccessibleName("本次热换电SOC读数")
        self.soc_summary.hide()
        form.addRow(self.soc_summary)
        self.zero_reference_summary = QPlainTextEdit(readOnly=True)
        self.zero_reference_summary.setAccessibleName("标零位复查记录")
        self.zero_reference_summary.setMaximumHeight(200)
        self.zero_reference_summary.hide()
        form.addRow(self.zero_reference_summary)
        for key, title in (
            ("operator", "测试人员"), ("test_name", "测试名称"),
            ("criterion", "测试规则 / 判据"), ("actual_result", "实际测试结果"), ("started_at", "开始时间"),
            ("ended_at", "结束时间"), ("criterion_source", "标准来源"),
            ("evidence", "关联证据"), ("notes", "备注"),
        ):
            if key in {"criterion", "actual_result", "evidence", "notes"}:
                widget = QPlainTextEdit()
                widget.setMinimumHeight(68)
                widget.setMaximumHeight(130)
                widget.textChanged.connect(lambda field=key: self._edit_field(field, self.fields[field].toPlainText()))
            else:
                widget = QLineEdit()
                widget.textChanged.connect(lambda value, field=key: self._edit_field(field, value))
            widget.setAccessibleName(title)
            if key in {"started_at", "ended_at"}:
                widget.setPlaceholderText("保留原始时间格式和时区；缺失可留空")
            self.fields[key] = widget
            form.addRow(title, widget)
        self.actual_result_label = form.labelForField(self.fields["actual_result"])
        self.discard_button = QPushButton("放弃本项未保存修改")
        self.discard_button.clicked.connect(self.discard_selected)
        form.addRow(self.discard_button)
        self.editor.setWidget(body)
        splitter.addWidget(self.editor)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([560, 660])
        layout.addWidget(splitter, 1)

        self.export_button = QPushButton("导出 CSV")
        self.export_button.clicked.connect(self.export)
        self.pdf_button = QPushButton("导出 PDF 报告")
        self.pdf_button.setToolTip("保存当前结果并直接生成 PDF，含运动曲线和换电记录")
        self.pdf_button.clicked.connect(lambda: self._start_job(export=True, report_format="pdf"))
        self.report_button = QPushButton("导出 HTML 报告")
        self.report_button.setToolTip("保存当前结果，生成含运动曲线与换电记录的离线 HTML 报告")
        self.report_button.clicked.connect(lambda: self._start_job(export=True, report_format="html"))
        self.choose_directory_button = QPushButton("选择导出目录")
        self.choose_directory_button.clicked.connect(self.choose_export_directory)
        self.open_directory_button = QPushButton("打开导出目录")
        self.open_directory_button.clicked.connect(self.open_export_directory)
        self.export_menu = QPushButton("导出")
        menu = QMenu(self.export_menu)
        self.export_menu.setMenu(menu)
        for item in (self.export_button, self.pdf_button, self.report_button,
                     self.choose_directory_button, self.open_directory_button):
            item.setParent(self)
            item.hide()
            menu.addAction(item.text(), item.click)
        menu.aboutToShow.connect(self._update_actions)
        self.export_menu.setVisible(not self.store.free_test)
        for item in (self.save_button, self.mark_tested_button, self.save_row_button, options_button, self.export_menu):
            item.setObjectName("secondary")
        self.actions.addWidget(self.export_menu)
        self.directory_label = _label(f"导出目录：{self.export_directory}")
        options.addWidget(self.directory_label)
        self._update_actions()

    def enable_ledger(self, sync, recover):
        """The manufacturing window supplies the existing authenticated sync action."""
        self.sync_button = QPushButton("同步台账")
        self.sync_button.setObjectName("primary")
        self.sync_button.setToolTip("保存本机修改，双向合并本轮实测和历史原件。运动片段按段保留，不提交报告。")
        self.sync_button.clicked.connect(sync)
        self.sync_button.setAccessibleName("保存修改并同步台账")
        self.recover_button = QPushButton("查找其他样品或轮次…", self)
        self.recover_button.setObjectName("secondary")
        self.recover_button.setToolTip("按 SN 或机器人编号查找原始日志、曲线和附件。已关闭轮次单独查看。")
        self.recover_button.clicked.connect(recover)
        self.final_button.setText("提交整机报告…")
        self.final_button.setToolTip("先同步台账。确认后统一归档、送审、生成 PDF 并发送飞书。")
        self.upload_button.hide()
        self.upload_button.setEnabled(False)
        self.reason_edit.setPlaceholderText("改判原因（必填） · 填写复测或更正依据")
        self.sn_label.setStyleSheet("font-size:16px;font-weight:600;color:#182f52")
        self.actions.setSpacing(10)
        self.actions.insertWidget(1, self.sync_button)
        self.more_button = QPushButton("更多")
        self.more_button.setObjectName("secondary")
        self.actions.addWidget(self.more_button)
        menu = QMenu(self.more_button)
        self.more_button.setMenu(menu)
        self.save_button.setText("仅保存本机")
        for widget in (self.save_button, self.recover_button, self.options_button):
            widget.hide()
            action = menu.addAction(widget.text(), widget.click)
            menu.aboutToShow.connect(lambda w=widget, a=action: a.setEnabled(w.isEnabled()))
        self.export_menu.hide()
        self.export_menu.menu().setTitle("导出报告")
        menu.addMenu(self.export_menu.menu())

        # The right-hand editor already includes the source for the selected row.
        self.table.setHorizontalHeaderLabels(["编号 / 来源ID", "测试项目", "本机结论", "编辑状态", "台账结论"])
        self.table.setColumnHidden(3, True)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setStyleSheet("""
            QTableWidget {border:1px solid #dce5f1; gridline-color:#edf2f9;}
            QTableWidget::item {padding:4px 7px;}
            QHeaderView::section {padding:8px 7px; color:#456080; font-weight:600; background:#f2f6fc; border:none;}
        """)
        bar = QHBoxLayout()
        self.ledger_status = _label()
        self.ledger_status.setAccessibleName("当前样品台账同步状态")
        self.ledger_status.setStyleSheet("color:#435d80; padding:6px 0;")
        bar.addWidget(self.ledger_status, 1)
        self.next_conflict = QPushButton("定位冲突")
        self.next_conflict.setObjectName("secondary")
        self.next_conflict.clicked.connect(self._locate_conflict)
        bar.addWidget(self.next_conflict)
        bar.addWidget(self.show_children)
        self.layout().insertLayout(1, bar)
        self.layout().setContentsMargins(8, 6, 8, 6)
        self.layout().setSpacing(6)

        splitter = self.editor.parentWidget()
        side = QWidget()
        side.setObjectName("decision")
        side.setStyleSheet("QWidget#decision {background:#f6f9fe; border-radius:8px; border:1px solid #dce5f1;}")
        pane = QVBoxLayout(side)
        pane.setContentsMargins(15, 12, 15, 12)
        pane.setSpacing(10)
        title = QHBoxLayout()
        self.review_label.setWordWrap(True)
        self.review_label.setStyleSheet("font-size:15px; font-weight:600; color:#19345b;")
        title.addWidget(self.review_label, 1)
        title.addWidget(QLabel("结论"))
        title.addWidget(self.fields["verdict"])
        title.addWidget(self.hand_verdict_label)
        pane.addLayout(title)
        self.conflict_detail = QPlainTextEdit(readOnly=True)
        self.conflict_detail.setAccessibleName("所选项目的台账冲突记录")
        self.conflict_detail.setMaximumHeight(128)
        pane.addWidget(self.conflict_detail)
        pane.addWidget(self.reason_edit)
        self.notice.setStyleSheet("color:#526786; font-size:13px;")
        pane.addWidget(self.notice)
        form = self.editor.widget().layout()
        for i, key in enumerate(("actual_result", "notes", "operator", "criterion", "test_name")):
            field = self.fields[key]
            label = form.labelForField(field)
            form.takeRow(field)
            form.insertRow(i, label, field)
        form.insertRow(2, self.mark_tested_button, self.save_row_button)
        self.decisions = {}
        for value in ("通过", "不通过"):
            button = QPushButton("复核" + value)
            button.clicked.connect(lambda checked=False, v=value: self._decide(v))
            self.decisions[value] = button
        form.insertRow(3, *self.decisions.values())
        form.setContentsMargins(0, 0, 10, 0)
        self.editor.setStyleSheet("QScrollArea{border:0;} QScrollArea>QWidget>QWidget{background:transparent;}")
        pane.addWidget(self.editor)
        splitter.addWidget(side)
        splitter.setSizes([550, 540])
        self.clear_ledger()
        self._update_actions()

    def set_platform_idle(self, idle):
        if self._platform_idle != idle:
            self._platform_idle = idle
            self._update_upload_actions()

    def clear_ledger(self, message="尚未同步台账。同步后可对照本机和各工位的结论。"):
        self._ledger_verdicts.clear()
        self._conflicts.clear()
        self.ledger_status.setText(message)
        self.ledger_status.setToolTip("")
        self._render_ledger()

    def show_sync_progress(self, text, preview):
        if preview:
            self._ledger_verdicts = dict(preview)
            self._render_ledger()
        self.ledger_status.setText(text + " · 台账仅供预览，等待原件核验和平台确认")

    def show_ledger(self, ledger):
        if ledger["sn"] != self.sn or "history_path" in ledger:
            return
        rows = ledger["rows"]
        self._ledger_verdicts = {r["row_key"]: r["original"] if r["applicable"] else "不适用" for r in rows}
        self._ledger_verdicts.update(ledger.get("subitem_verdicts", {}))
        # Some robot-only subitems (e.g. each hand) have no separate local editor.
        # Keep their conflicts visible under the parent, without changing its verdict.
        conflicts = ledger.get("conflicts", [])
        local_keys = {r["row_key"] for r in self._rows}
        self._conflicts = {}
        for c in conflicts:
            key = c["row_key"]
            self._ledger_verdicts[key] = "冲突"
            target = key if key in local_keys else key.split("/")[0]
            self._conflicts.setdefault(target, []).append(c)
        applicable = [r for r in rows if r["applicable"]]
        passed = sum(r.get("display", r["original"]) == "通过" for r in applicable)
        parts = [f"上次读取 {datetime.now():%H:%M:%S}", f"第 {ledger['cycle_id'].rsplit('#', 1)[-1]} 轮",
                 f"台账通过 {passed}/{len(applicable)}", f"未上传 {ledger['unsent']} 条"]
        if ledger.get("recovered"):
            parts.append(f"本机已刷新，核验 {ledger['recovered']} 份历史文件，补回 {ledger.get('recovered_originals', 0)} 份日志或附件")
        if review := ledger.get("head_gate"):
            parts.append("带交互头整机 " + review["status"])
        if move := ledger.get("transfer"):
            parts.append(f"本次拉取台账 {move['pulled']} 条，上传 {move['uploaded']} 条，本机新增运动片段 {move['segments']} 段")
        if ledger.get("reimage_notice") and ledger["reimage_notice"] not in ledger.get("problems", ()):
            parts.append(ledger["reimage_notice"])
        if conflicts:
            parts.append(f"冲突 {len(conflicts)} 项（含子项）")
        different = [r["row_key"] for r in self._rows if r.get("edited")
                     and self._ledger_verdicts.get(r["row_key"]) not in (r["verdict"], "冲突")]
        if different:
            parts.append(f"{len(different)} 项与本机修改不同，请核对")
        if ledger["cycle_state"] == "CLOSED":
            parts.append("本轮已关闭")
        if ledger.get("upload_allowed") is False:
            parts.append("仅查看，请更新软件后补传")
        parts.extend(ledger.get("problems", []))
        if ledger.get("summary_issue"):
            parts.append(ledger["summary_issue"])
        backup = ledger.get("backup") or {}
        from .desktop_ledger import delivery_text, head_backup_notice

        if notice := head_backup_notice(backup):
            parts.append(notice)
        if backup.get("complete") is False:
            if (ledger.get("recovery_notes") and backup.get("fingerprint")
                    and backup.get("missing") == ["历史原件待核对，尚未完成本轮合并"]):
                parts.append("机身原件已备份，历史合并待核对" if backup.get("head_scope") == "workstation"
                             else "本机原件已备份，历史合并待核对")
            elif backup.get("fingerprint"):
                parts.append("平台已接收可读原件，备份待补全 · " + "、".join(backup.get("missing", [])[:2]))
            else:
                parts.append("原件备份未完成 · " + "、".join(backup.get("missing", [])[:2] or ["请重试同步"]))
        self.ledger_status.setToolTip("\n".join(backup.get("missing", [])))
        if ledger.get("last_receipt"):
            parts.append(delivery_text(ledger["last_receipt"], ledger.get("basis_digest"), ledger.get("wireless_review"), backup))
        self.ledger_status.setText("  ·  ".join(parts))
        self._render_ledger()
        if conflicts:
            self.notice.setText("点「定位冲突」核对各工位的实测记录，确认后再同步。")
        elif different:
            self.notice.setText("本机修改与台账有差异，请先核对两列结论。")
        elif ledger.get("head_gate", {}).get("issues"):
            self.notice.setText("带交互头机型还需处理 " + "、".join(ledger["head_gate"]["issues"]))
        elif (not ledger["unsent"] and ledger.get("upload_allowed") and not ledger.get("problems")
              and ledger["cycle_state"] != "CLOSED" and backup.get("complete") is not False):
            self.notice.setText("本轮记录已同步。点击「提交整机报告」核对人员并送审。")

    def _render_ledger(self):
        colors = {"通过": "#087955", "不通过": "#b7353c", "冲突": "#a75900", "未测试": "#697f99"}
        for index, row in enumerate(self._visible_rows):
            item = self.table.item(index, 4)
            verdict = self._ledger_verdicts.get(row["row_key"], "—")
            item.setText(verdict)
            item.setToolTip("上次同步的台账结论 · " + verdict)
            for column in (2, 4):
                cell = self.table.item(index, column)
                cell.setForeground(QColor(colors.get(cell.text(), "#466483")))
        self.next_conflict.setVisible(bool(self._conflicts))
        self._show_conflict()

    def _locate_conflict(self):
        keys = list(self._conflicts)
        if not keys:
            return
        key = keys[(keys.index(self._selected_key) + 1) % len(keys)] if self._selected_key in keys else keys[0]
        if "/" in key:
            self.show_children.setChecked(True)
        for index, row in enumerate(self._visible_rows):
            if row["row_key"] == key:
                self.table.setCurrentCell(index, 0)
                self.editor.verticalScrollBar().setValue(0)
                return
        self.notice.setText(f"{key} 没有独立的本机编辑项，请在「工厂平台」核对原件或复测。")

    def _show_conflict(self):
        from .desktop_ledger import conflict_details

        items = self._conflicts.get(self._selected_key, [])
        self.conflict_detail.setVisible(bool(items))
        self.conflict_detail.setPlainText("\n\n".join(
            f"{item['row_key']} · {item['reason']}\n{conflict_details(item)}" for item in items))

    def set_sn(self, sn):
        """Return false if an in-flight job prevents changing the selected SN."""
        if self.busy or self.closing:
            return False
        sn = str(sn or "").strip()
        if self.sync_button and self.sn != sn:
            self.clear_ledger()
        self.sn = sn
        self._selected_key = None
        self.sn_label.setText(f"SN  {self.sn}" if self.sn else "请先在上方选择或打开样品 SN")
        self.refresh()
        return True

    def show_head_summary(self, snapshot):
        from . import head_versions, interactive_head

        if not snapshot or snapshot["sn"] != self.sn:
            self.head_summary.clear()
            self.head_summary.hide()
            return
        capture = snapshot["capture"]
        rows = [r for r in self._rows if r.get("sample_id") == self.sn]
        batch = next((r.get("board_batch") for r in rows if r["row_key"] == "SYS-001/RP002"), None)
        wireless = interactive_head.main_wireless(self.store, snapshot, batch)
        review = interactive_head.acceptance(snapshot, wireless)
        overall = interactive_head.combine(interactive_head.body_status(rows), review["status"])
        text = [f"整机结论 {overall}", "SYS-014 主控 Wi-Fi " + wireless.get("SYS-014", "未测试"),
                "交互头 Wi-Fi " + interactive_head.head_wifi_status(snapshot),
                "SYS-015 主控 AP " + wireless.get("SYS-015", "未测试"),
                "SYS-016 交互头联调（本机记录）", "版本核对 " + review["items"]["三板版本"]]
        if capture:
            for board, package, target, actual, state in interactive_head.comparison(snapshot):
                name = "BMS 软件包" if package == "roboparty-bms" else head_versions.NAMES[board]
                text.append(f"{name} {actual or '未读到'}" + ("" if state == "通过" else f"（要求 {target}）"))
        else:
            text.append("未读取版本")
        for key in interactive_head.CHECKS:
            row = snapshot["checks"].get(key, {})
            name, _ = interactive_head.check_label(key, row)
            text.append(f"{name} {interactive_head.RESULTS.get(row.get('result'), '未测试')}")
        for key in ("network", "gamepad"):
            if row := snapshot["checks"].get(key):
                text.append(row["note"])
        self.head_summary.setText(" · ".join(text))
        self.head_summary.show()

    def refresh(self):
        if self.busy or self.closing:
            return False
        previous = {r["row_key"]: (r["source_token"], r["edit_token"], r["verdict"])
                    for r in self._rows if r.get("sample_id") == self.sn}
        try:
            self.show_head_summary(None)
            self._rows = self.store.report_rows(self.sn) if self.sn else []
            if self.sn and self.store.has_interactive_head(self.sn):
                from . import interactive_head
                self.show_head_summary(interactive_head.current(self.store, self.sn))
        except Exception as exc:
            # Never show another SN's rows after a failed switch/read.
            self._rows = []
            self._render_rows()
            self.notice.setText(f"读取本地汇总失败：{exc}。未保存编辑已保留。")
            return False
        changes = [r["row_key"] for r in self._rows if r["row_key"] in previous
                   and previous[r["row_key"]] != (r["source_token"], r["edit_token"], r["verdict"])]
        if changes:
            self.revision += 1
            if self.sync_button:
                self._ledger_verdicts.update(dict.fromkeys(changes, "待同步"))
                self.ledger_status.setText("本机记录已更新，待同步。同步前会自动读取本轮最新记录。")
            self.results_changed.emit(self.sn)
        self._render_rows()
        pending = len(self._drafts.get(self.sn, {}))
        if pending:
            self.notice.setText(f"还有 {pending} 项修改未保存。")
        elif self.store.free_test:
            self.notice.setText("选择要修改的项目。自由测试结果只保存在本机。")
        elif self.sn and self.sync_button:
            self.notice.setText("修改后点「同步台账」。提交整机报告时需确认测试人和提交人。")
        elif self.sn:
            self.notice.setText("上传结果可选单项或多项。全部测完后，可直接提交整机报告，确认后发往飞书。")
        else:
            self.notice.setText("也可以在「本机历史」双击记录打开。")
        return True

    def _row(self):
        return next((row for row in self._rows if row["row_key"] == self._selected_key), None)

    def pending_count(self, sn):
        return len(self._drafts.get(sn, {}))

    def _effective(self, row):
        return {**row, **self._drafts.get(self.sn, {}).get(row["row_key"], {}).get("fields", {})}

    def _render_rows(self):
        self._loading = True
        self._visible_rows = [row for row in self._rows if self.show_children.isChecked() or row.get("level") != "子项"]
        self.table.setRowCount(len(self._visible_rows))
        selected = 0
        from . import reimage
        labels = reimage.labels(self.store, self.sn, self._visible_rows) if self.sn and self.sync_button else {}
        for index, source in enumerate(self._visible_rows):
            row = self._effective(source)
            pending = row["row_key"] in self._drafts.get(self.sn, {})
            edited = "未保存" if pending else ("已编辑" if row.get("edited") else "机器人摘要" if row.get("robot_summary") else "来源结果")
            if row["row_key"] in labels:
                edited += " · " + labels[row["row_key"]]
            code = row.get("source_id") if row.get("level") == "子项" else row.get("case_code")
            name = ("    " if row.get("level") == "子项" else "") + str(row.get("test_name", ""))
            if pending and self.sync_button:
                name += "  · 未保存"
            issue = motor_detail_issue(row["row_key"], row.get("actual_result"), row.get("verdict"))
            verdict = row.get("verdict")
            if labels.get(row["row_key"]) == "镜像升级，需补测":
                verdict = "需补测"
            if issue and verdict == "通过":
                verdict = "待复核"
            if issue:
                name += "  · 明细不全"
            for column, value in enumerate((code, name, verdict, edited, row.get("source_kind"))):
                item = QTableWidgetItem(str(value or ""))
                item.setToolTip(issue or str(value or ""))
                self.table.setItem(index, column, item)
            if row["row_key"] == self._selected_key:
                selected = index
        simulated = any(row.get("source_kind") == "simulated" for row in self._rows)
        self.source_notice.setText("模拟数据 simulated · 本页包含模拟来源，不能视为实机验收。" if simulated else "本页仅汇总本地结果；来源为 ROS 2 也不等于完成实机验收。")
        font = self.source_notice.font()
        font.setBold(simulated)
        self.source_notice.setFont(font)
        self.source_notice.setVisible(simulated or not self.sync_button)
        if self.sync_button:
            self._render_ledger()
        if self._visible_rows:
            self.table.selectRow(selected)
            self._selected_key = self._visible_rows[selected]["row_key"]
        else:
            self._selected_key = None
        self._loading = False
        self._load_editor()
        self._update_actions()

    def _selection_changed(self, current_row, _column, _previous_row, _previous_column):
        if not self._loading and 0 <= current_row < len(self._visible_rows):
            self._selected_key = self._visible_rows[current_row]["row_key"]
            self._load_editor()

    @staticmethod
    def _not_applicable(row):
        return str(row.get("model", "")).strip() in {"28", "RP1 · 28轴", "28轴"} and row.get("case_code") == "SYS-011"

    def _load_editor(self):
        source = self._row()
        if self.sync_button:
            self._show_conflict()
        self._loading = True
        row = self._effective(source) if source else {}
        if source:
            simulation = "（模拟数据，不代表实机验收）" if row.get("source_kind") == "simulated" else ""
            origin = (row["robot_summary"] + "\n") if row.get("robot_summary") else ""
            self.identity_label.setText(
                f"SN：{self.sn}　机型：{self.store.model_label(self.sn)}　分类：{row.get('category', '')}\n"
                f"本地编号：{row.get('case_code', '')}　层级：{row.get('level', '')}\n"
                f"原始来源ID：{row.get('source_id') or '—'}　记录ID：{row.get('record_id') or '—'}\n"
                f"数据来源：{row.get('source_kind') or '未知'} {simulation}\n"
                f"{origin}来源结论：{row.get('original_verdict') or '未知'}；人工修改记录：{row.get('edit_token', 0)}（导出时自动附带追溯清单）"
            )
        else:
            self.identity_label.setText("请先打开整机SN，再选择项目。")
        self.soc_summary.setText(row.get("soc_summary", ""))
        self.soc_summary.setVisible(bool(self.soc_summary.text()))
        zero_summary = row.get("zero_reference_summary", "")
        if zero_summary:
            zero_summary += "\n\n本机证据 " + row["zero_reference_evidence"]
        self.zero_reference_summary.setPlainText(zero_summary)
        self.zero_reference_summary.setVisible(bool(zero_summary))
        verdict = self.fields["verdict"]
        suffix = "" if self.sync_button else " · 最终结论"
        self.review_label.setText(f"{row['row_key']} · {row['test_name']}{suffix}" if source else "请先选择项目")
        if self._selected_key == "SYS-009":
            self.identity_label.setText(
                self.identity_label.text()
                + "\n站立时长要求为 2 小时。正常结束的记录不足 2 小时时，人工填写最终结论须登记复核人和理由。"
            )
        if self._selected_key == "SYS-010/running":
            self.identity_label.setText(self.identity_label.text() + "\n当前无跑步策略且尚未测试时，可将跑步登记为「不适用」。")
        if row.get("child_summary"):
            self.identity_label.setText(self.identity_label.text() + "\n" + row["child_summary"])
        self.actual_result_label.setText("父项记录（可编辑）" if row.get("child_summary") else "实测记录" if self.sync_button else "实际测试结果")
        hand = row.get("case_code") == "SYS-013"
        verdict.setVisible(not hand)
        self.hand_verdict_label.setVisible(hand)
        if hand:
            self.hand_verdict_label.setText(f"{row['verdict']}（自动判定）　可编辑测试人员和备注")
        verdict.clear()
        verdict.addItems(["不适用"] if self._not_applicable(row) else VERDICTS)
        if self._selected_key == "SYS-001":
            from .factory_ledger import board_issue

            reason = board_issue({r["row_key"]: self._effective(r) for r in self._rows})
            verdict.model().item(verdict.findText("不适用")).setEnabled(False)
            if reason:
                verdict.model().item(verdict.findText("通过")).setEnabled(False)
                self.identity_label.setText(self.identity_label.text() + "\n" + reason)
            elif row.get("verdict") == "待复核":
                self.identity_label.setText(self.identity_label.text() +
                    "\n同一批次的 17 项均已通过。请核对本轮证据并确认主项结论，无需重复测试。")
        if source and self._selected_key == "SYS-010/running" and source["verdict"] not in {"未测试", "不适用"}:
            verdict.model().item(verdict.findText("不适用")).setEnabled(False)
        for key, widget in self.fields.items():
            value = str(row.get(key) or "")
            if isinstance(widget, QPlainTextEdit):
                widget.setPlainText(value)
            elif isinstance(widget, QComboBox):
                widget.setCurrentText("不适用" if self._not_applicable(row) else value)
            else:
                widget.setText(value)
        self._loading = False
        self._update_actions()

    def _edit_field(self, key, value):
        row = self._row()
        if self._loading or self.busy or self.closing or not row:
            return
        if key == "verdict" and self._not_applicable(row):
            value = "不适用"
        drafts = self._drafts.setdefault(self.sn, {})
        draft = drafts.setdefault(row["row_key"], {"row_key": row["row_key"], "source_token": row.get("source_token", ""),
            "edit_token": row.get("edit_token", 0), "fields": {}, "_base": {k: row.get(k) for k in EDITABLE_FIELDS}})
        if key == "verdict":
            draft.pop("reason", None)
        if value == str(row.get(key) or ""):
            draft["fields"].pop(key, None)
        else:
            draft["fields"][key] = value
        if not draft["fields"]:
            drafts.pop(row["row_key"], None)
        index = next((index for index, visible in enumerate(self._visible_rows) if visible["row_key"] == row["row_key"]), -1)
        effective = self._effective(row)
        if index >= 0:
            name = ("    " if row.get("level") == "子项" else "") + str(effective.get("test_name", ""))
            self.table.item(index, 1).setText(name + ("  · 未保存" if self.sync_button and row["row_key"] in drafts else ""))
            self.table.item(index, 2).setText(str(effective.get("verdict", "")))
            self.table.item(index, 3).setText("未保存" if row["row_key"] in drafts else ("已编辑" if row.get("edited") else "机器人摘要" if row.get("robot_summary") else "来源结果"))
        self.notice.setText(f"有 {len(drafts)} 项修改待保存，可一次保存多项。" if drafts else "没有待保存的修改。")
        self._update_actions()

    def _reason_changed(self, value):
        draft = self._drafts.get(self.sn, {}).get(self._selected_key)
        if draft is not None and not self.busy:
            draft["reason"] = value.strip()

    @staticmethod
    def reconcile_draft(draft, row):
        """Rebase identical or independent metadata changes, never changed evidence."""
        base = draft.pop("_base", None)
        if not base or draft["source_token"] != row["source_token"] or draft["edit_token"] == row["edit_token"]:
            return
        fields = draft["fields"]
        changed = {k for k, v in base.items() if row.get(k) != v}
        pending = {k for k, v in fields.items() if row.get(k) != v}
        if pending and (pending & changed or (changed - {"operator", "notes"} and pending - {"operator", "notes"})):
            return
        draft["edit_token"] = row["edit_token"]
        draft["fields"] = {k: v for k, v in fields.items() if k in pending}

    def apply_operator(self):
        name = self.operator_edit.text().strip()
        if not name or self.busy or self.closing:
            return
        selected = self._selected_key
        count = 0
        for row in self._rows:
            effective = self._effective(row)
            if effective.get("verdict") in {"未测试", "不适用"} and not row.get("edited") and row["row_key"] not in self._drafts.get(self.sn, {}):
                continue
            self._selected_key = row["row_key"]
            self._edit_field("operator", name)
            count += 1
        self._selected_key = selected
        self._render_rows()
        self.notice.setText(f"已为 {count} 个已测 / 已编辑项填写人员；点击保存或导出后生效。")

    def discard_selected(self):
        if self.busy or self.closing:
            return
        self._drafts.get(self.sn, {}).pop(self._selected_key, None)
        self._render_rows()
        self.notice.setText("已放弃本项尚未保存的修改；原始记录与已保存最终版未改动。")

    def save_station(self):
        self._start_job(export=False, station_only=True)

    def save(self):
        self._start_job(export=False)

    def mark_tested(self):
        row = self._row()
        if not row or not self.mark_tested_button.isEnabled():
            return
        self.fields["verdict"].setCurrentText("待复核")
        note = self.fields["notes"]
        if COMPLETED_NOTE not in note.toPlainText().splitlines():
            note.appendPlainText(COMPLETED_NOTE)
        self.notice.setText(f"{row['row_key']} 已标记现场测试完成，结论待复核。点击保存后生效。")

    def _decide(self, value):
        row = self._row()
        if not row or not self.decisions[value].isEnabled() or self._effective(row)["verdict"] != "待复核":
            return
        self.fields["verdict"].setCurrentText(value)
        self.save_selected()

    def save_selected(self):
        draft = self._drafts.get(self.sn, {}).get(self._selected_key)
        if draft:
            self._start_job(export=False, selected_drafts=[deepcopy(draft)])

    def export(self):
        self._start_job(export=True)

    def _review_short_standing(self, duration, verdict):
        dialog = QDialog(self)
        dialog.setWindowTitle("站立时长人工复核")
        form = QFormLayout(dialog)
        form.addRow(_label(
            f"本段实际采集 {duration:.3f} 秒，少于 {STANDING_MINIMUM_SECONDS} 秒。"
            f"请核实并说明将本项判为「{verdict}」的理由。"
        ))
        reviewer = QLineEdit()
        reviewer.setAccessibleName("站立复核人")
        reviewer.setPlaceholderText("本人中文姓名")
        reviewer.setMaxLength(60)
        form.addRow("复核人", reviewer)
        reason = QLineEdit()
        reason.setAccessibleName("站立复核理由")
        reason.setPlaceholderText("填写现场复核依据")
        reason.setMaxLength(1000)
        form.addRow("复核理由", reason)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("确认复核")

        def validate():
            save.setEnabled(valid_standing_review(reviewer.text().strip(), reason.text().strip()))

        reviewer.textChanged.connect(validate)
        reason.textChanged.connect(validate)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        validate()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted and save.isEnabled()
        review = {"reviewer": reviewer.text().strip(), "reason": reason.text().strip()} if accepted else None
        dialog.deleteLater()
        return review

    def _review_drafts(self, sn, drafts, issues):
        dialog = QDialog(self)
        dialog.setWindowTitle(f"{sn} · 核对待保存项目")
        dialog.resize(820, 540)
        layout = QVBoxLayout(dialog)
        layout.addWidget(_label("选择每项的保存方式。暂缓的草稿留在此窗口，可先保存其余项目；全部处理后可导出最终版。"))
        table = QTableWidget(len(issues), 3)
        table.setHorizontalHeaderLabels(["项目", "需要核对的原因", "保存方式"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(table)
        detail = QPlainTextEdit(readOnly=True)
        detail.setAccessibleName("最新证据与本次草稿")
        layout.addWidget(detail)
        decisions, descriptions = {}, []
        for draft in drafts:
            key = draft["row_key"]
            if key not in issues:
                continue
            row, reason, can_apply = issues[key]
            index = len(descriptions)
            table.setItem(index, 0, QTableWidgetItem(key))
            table.setItem(index, 1, QTableWidgetItem(reason))
            choice = QComboBox()
            choice.addItem("暂缓，保留草稿", "defer")
            if can_apply:
                choice.addItem("按最新证据保存草稿字段", "apply")
                if set(draft["fields"]) == {"operator"} and draft["edit_token"] == row["edit_token"]:
                    choice.setCurrentIndex(1)
            choice.addItem("采用最新记录，放弃本项草稿", "latest")
            table.setCellWidget(index, 2, choice)
            decisions[key] = choice
            lines = [f"{key} · {row['test_name']} · 最新结论：{row['verdict']}",
                     row.get("actual_result", ""), row.get("criterion", ""), row.get("evidence", "")]
            for field, value in draft["fields"].items():
                lines.append(f"{self.fields[field].accessibleName()}　最新：{row[field] or '（空）'}　草稿：{value or '（空）'}")
            descriptions.append("\n\n".join(filter(None, lines)))
        table.resizeColumnsToContents()
        table.horizontalHeader().setStretchLastSection(True)
        table.currentCellChanged.connect(lambda i, *_: detail.setPlainText(descriptions[i]) if i >= 0 else None)
        table.setCurrentCell(0, 0)
        detail.setPlainText(descriptions[0])
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("按所选方式保存")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not accepted:
            return None
        selected = []
        for draft in drafts:
            key = draft["row_key"]
            if key in decisions:
                action = decisions[key].currentData()
                if action == "defer":
                    continue
                row = issues[key][0]
                draft = dict(draft, source_token=row["source_token"], edit_token=row["edit_token"])
                draft.pop("standing_review", None)
                draft.pop("reason", None)
                if action == "latest":
                    draft["fields"] = {}
            selected.append(draft)
        return selected

    def save_then(self, callback):
        if self.busy or self.closing or not self.sn:
            return
        if not self.pending_count(self.sn) and self.station_edit.currentText().strip() == self._station_saved:
            if self.refresh():
                callback()
        else:
            self._start_job(export=False, after_save=callback)

    def _start_job(self, *, export, station_only=False, report_format=None, selected_drafts=None, after_save=None):
        if self.busy or self.closing or (not self.sn and not station_only):
            return
        station = self.station_edit.currentText().strip()
        sn = self.sn
        drafts = selected_drafts if selected_drafts is not None else deepcopy(list(self._drafts.get(sn, {}).values()))
        if station_only:
            drafts = []
        self._saving_keys = {d["row_key"] for d in drafts}
        partial = not station_only and bool(self._drafts.get(sn, {}).keys() - self._saving_keys)
        if drafts:
            self.refresh()
        by_key = {row["row_key"]: row for row in self._rows}
        for draft in drafts:
            if draft["row_key"] not in by_key:
                self.notice.setText("找不到对应项目，已保留草稿。请核对样品 SN 和机型。")
                return
            self.reconcile_draft(draft, by_key[draft["row_key"]])
            if draft["row_key"] != "SYS-009" or draft.get("standing_review"):
                continue
            row = by_key["SYS-009"]
            verdict = draft["fields"].get("verdict")
            if (verdict not in {"通过", "不通过"} or verdict == row["verdict"]
                    or draft["source_token"] != row["source_token"] or draft["edit_token"] != row["edit_token"]):
                continue
            from .factory_result_summary import standing_review_context

            context = standing_review_context(self.store, sn, row=row)
            if (context["state"] == "sealed" and context["duration_seconds"] is not None
                    and not context["duration_satisfied"]):
                approval = self._review_short_standing(context["duration_seconds"], verdict)
                if approval is None:
                    self.notice.setText("未保存本次站立复核。未保存编辑已保留。")
                    return
                draft["standing_review"] = approval
                draft["reason"] = approval["reason"]
        rejudgments = [draft for draft in drafts if
            not draft.get("standing_review") and not draft.get("reason")
            and by_key[draft["row_key"]].get("verdict") in {"通过", "不通过", "中断"}
            and "verdict" in draft["fields"]
            and draft["fields"]["verdict"] != by_key[draft["row_key"]]["verdict"]]
        if rejudgments:
            reason, accepted = QInputDialog.getText(self, "记录改判原因", "本次修改已有结论的原因（自动记录本机账号和时间）：")
            if not accepted or not reason.strip():
                self.notice.setText("未保存改判；请填写原因。原始数据和日常采集不受影响。")
                return
            for draft in rejudgments:
                draft["reason"] = reason.strip()
        directory = self.export_directory

        def operation(on_saved):
            self.store.save_report_edits(sn, drafts, station_id=station)
            on_saved(sn, station, station_only)
            if partial:
                return None
            if report_format:
                return self.store.export_test_report(sn, directory, file_format=report_format)
            return self.store.export_result_summary(sn, directory) if export else None

        job = _SummaryJob(operation)
        self._job = job
        self._review_request = (sn, drafts, export, report_format, after_save)
        self._review_error = None
        self._job_saved = False
        self.busy = True
        self.busy_changed.emit(True)
        message = "正在保存并导出 CSV…" if export else "正在保存修改…"
        self.notice.setText(f"正在生成 {report_format.upper()} 报告及曲线…" if report_format else message)
        self._update_actions()
        job.persisted.connect(self._edits_saved)
        job.completed.connect(lambda path: self._job_completed(path, station_only, report_format))
        job.failed.connect(self._job_failed)
        job.finished.connect(self._job_finished)
        job.finished.connect(lambda: _JOBS.discard(job))
        job.finished.connect(job.deleteLater)
        _JOBS.add(job)
        job.start()

    def _edits_saved(self, sn, station, station_only):
        self._job_saved = True
        self._station_saved = station
        if not station_only:
            pending = self._drafts.get(sn, {})
            for key in self._saving_keys:
                pending.pop(key, None)
            if not pending:
                self._drafts.pop(sn, None)
        self.saved.emit()

    def _job_completed(self, path, station_only, report_format):
        if path:
            self.last_export = str(path)
            if not report_format:
                self.exported.emit(self.last_export)
        self._job_message = f"已导出：{path}" if path else ("上位机编号已保存。" if station_only else "修改已保存到本机。")
        if not station_only and (remaining := self._drafts.get(self.sn)):
            self._job_message = f"已处理 {len(self._saving_keys)} 项；仍有 {len(remaining)} 项草稿待核对，本次未导出。"

    def _job_failed(self, exc):
        from .factory_result_summary import ReportReviewRequired
        if isinstance(exc, ReportReviewRequired):
            self._review_error = exc
        if self._job_saved:
            self._job_message = f"结果已保存，导出失败：{exc}。可直接重试导出。"
        else:
            self._job_message = f"保存失败：{exc}。未保存编辑已保留，可核对后重试。"

    def _job_finished(self):
        self._job = None
        self.busy = False
        if not self.closing:
            self.refresh()
        self.notice.setText(getattr(self, "_job_message", "任务已结束。"))
        self._update_actions()
        self.busy_changed.emit(False)
        sn, drafts, export, report_format, after_save = self._review_request
        self._review_request = None
        if self._review_error is not None and not self.closing:
            error, self._review_error = self._review_error, None
            if self.sn == sn:
                selected = self._review_drafts(sn, drafts, error.issues)
                if selected:
                    self._start_job(export=export, report_format=report_format, selected_drafts=selected, after_save=after_save)
                else:
                    self.notice.setText("本次未保存，全部待处理草稿仍在当前窗口。")
        elif after_save and self._job_saved and not self.closing and self.sn == sn and not self.pending_count(sn):
            after_save()

    def _update_actions(self, *_args):
        idle = not self.busy and not self.closing
        has_sn = bool(self.sn)
        self.station_edit.setEnabled(idle)
        self.station_save_button.setEnabled(idle and self.station_edit.currentText().strip() != self._station_saved)
        self.operator_edit.setEnabled(idle and has_sn)
        self.apply_operator_button.setEnabled(idle and has_sn)
        self.refresh_button.setEnabled(idle and has_sn)
        self.show_children.setEnabled(idle and has_sn)
        self.table.setEnabled(idle and has_sn)
        self.editor.setEnabled(idle and self._row() is not None)
        row = self._row()
        draft = self._drafts.get(self.sn, {}).get(self._selected_key, {})
        changed = draft.get("fields", {}).get("verdict")
        self.reason_edit.setVisible(bool(row and row["verdict"] in {"通过", "不通过", "中断"} and changed and changed != row["verdict"]))
        self.reason_edit.setEnabled(idle)
        self.reason_edit.blockSignals(True)
        self.reason_edit.setText(draft.get("reason", ""))
        self.reason_edit.blockSignals(False)
        for key, field in self.fields.items():
            field.setEnabled(bool(idle and row and (row["case_code"] != "SYS-013" or key in {"notes", "operator"})))
        self.mark_tested_button.setEnabled(bool(idle and row and row["case_code"] != "SYS-013"
            and not self._not_applicable(row) and self._effective(row)["verdict"] in {"未测试", "待复核"}))
        self.mark_tested_button.setVisible(self.mark_tested_button.isEnabled())
        for value, button in getattr(self, "decisions", {}).items():
            field = self.fields["verdict"]
            option = field.model().item(field.findText(value))
            pending_review = bool(row and self._effective(row)["verdict"] == "待复核" and not self._not_applicable(row))
            button.setVisible(pending_review)
            button.setEnabled(bool(pending_review and option and option.isEnabled() and field.isEnabled()
                                   and row["row_key"] not in self._conflicts))
        self.save_row_button.setEnabled(idle and self._selected_key in self._drafts.get(self.sn, {}))
        self.discard_button.setEnabled(idle and self._selected_key in self._drafts.get(self.sn, {}))
        pending = self.pending_count(self.sn)
        self.save_row_button.setVisible(pending > 1 and self.save_row_button.isEnabled())
        save_label = "仅保存本机" if self.sync_button else "保存修改"
        self.save_button.setText(f"{save_label}（{pending}）" if pending else save_label)
        self.save_button.setEnabled(idle and has_sn)
        self.export_button.setEnabled(idle and has_sn)
        self.pdf_button.setEnabled(idle and has_sn and not self.store.free_test)
        self.report_button.setEnabled(idle and has_sn and not self.store.free_test)
        self.choose_directory_button.setEnabled(idle)
        self.open_directory_button.setEnabled(idle and self.export_directory.is_dir())
        for action, item in zip(self.export_menu.menu().actions(), (self.export_button, self.pdf_button,
                self.report_button, self.choose_directory_button, self.open_directory_button)):
            action.setEnabled(item.isEnabled())
        if self.sync_button:
            self.sync_button.setText("保存并同步" if pending else "同步")
            if row and not row.get("child_summary"):
                self.actual_result_label.setText("原始实测" if self._effective(row)["verdict"] != row.get("original_verdict") else "实测记录")
            self.next_conflict.setEnabled(idle)
        self._update_upload_actions()

    def _update_upload_actions(self):
        enabled = bool(self.sn and not self.busy and not self.closing and self._platform_idle)
        if self.sync_button:
            self.recover_button.setEnabled(not self.busy and not self.closing and self._platform_idle)
        primary = self.sync_button if self.sync_button else getattr(self, "upload_button", None)
        for button in (primary, getattr(self, "final_button", None)):
            if button is not None:
                button.setEnabled(enabled)

    def choose_export_directory(self):
        if self.busy or self.closing:
            return
        directory = QFileDialog.getExistingDirectory(self, "选择结果汇总导出目录", str(self.export_directory))
        if directory:
            self.export_directory = Path(directory)
            self.directory_label.setText(f"导出目录：{self.export_directory}")
            self._update_actions()

    def open_export_directory(self):
        if not self.busy and not self.closing and self.export_directory.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.export_directory)))

    def shutdown(self):
        """An in-flight local write finishes naturally; never terminate its thread."""
        self.closing = True
        self._update_actions()
        return not self.busy

    def closeEvent(self, event):
        if self.shutdown():
            super().closeEvent(event)
        else:
            event.ignore()
