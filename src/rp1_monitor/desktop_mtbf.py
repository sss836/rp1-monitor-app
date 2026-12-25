"""MTBF 运行 panel: start or end the connected robot's run segments and follow each sample's hours.

Run records are unverified operating time. Ending a segment ends its recording only; the robot keeps
running its policy. Every network step goes through the platform window's ``request`` (a background
job), and the panel works without a platform login (robot and this desktop only).
"""

import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import mtbf_result, desktop_mtbf_flow
from .desktop_mtbf_result import ResultDialog
from .desktop_mtbf_trend import CheckpointChart
from .mtbf_events import ACTIONS

NOTICE = ("请先在机器人端停止推理，再结束记录并登记问题。切换动作自动分段，换电、休息或维修请暂停记录。"
          "MTBF 离线任务会配置用户级开机采集，取出全部原件后停止续记。")


def _plan_name(code):
    if code == mtbf_result.DAILY:
        return "日常测试"
    return "按 SN 记录" if (code or "").startswith("AUTO-SN-") else (code or "待关联")


def _label(value="", name="cardHint"):
    widget = QLabel(str(value))
    widget.setObjectName(name)
    widget.setWordWrap(True)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def clock(seconds):
    seconds = int(round(max(0, seconds or 0), 3))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def _number(value, unit, digits=1):
    return "—" if value is None else f"{value:.{digits}f}{unit}"


def key_text(key):
    if not key:
        return "暂无关键数据（每5分钟一个检查点）"
    ratio = key["missing_ratio"]
    return " · ".join((
        "电机最高温 " + _number(key["motor_temperature_max"], "℃"),
        "MOS最高温 " + _number(key["mos_temperature_max"], "℃"),
        "最低电量 " + _number(key["battery_soc_min"], "%"),
        "最低电压 " + _number(key["battery_voltage_min"], "V", 2),
        f"异常 {key['exception_count']} 次",
        "缺失率 " + ("—" if ratio is None else f"{ratio * 100:.2f}%"),
        f"样本 {key['observations']}",
    ))


def _local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""


def _table(headers, name):
    table = QTableWidget(0, len(headers))
    table.setAccessibleName(name)
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().setDefaultSectionSize(34)
    table.setShowGrid(False)
    table.setAlternatingRowColors(True)
    table.setStyleSheet("""
      QTableWidget {background:white;alternate-background-color:#f6f9fc;color:#213955;
          border:1px solid #d6e2ee;border-radius:8px;font-size:14px;}
      QHeaderView::section {background:#eaf1f8;border:0;color:#455f79;font-size:13px;
          font-weight:600;padding:8px 2px;}
      QTableWidget::item {padding:1px;border:0;}
    """)
    table.horizontalHeader().setStretchLastSection(False)
    table.horizontalHeader().setMinimumSectionSize(42)
    return table


def _fill(table, rows):
    table.setRowCount(len(rows))
    for index, row in enumerate(rows):
        for column, value in enumerate(row):
            cell = QTableWidgetItem(str(value))
            cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.setToolTip(str(value))
            if (column == 4 and value in {"人工中断", "失联", "故障停止"}) or (column == 5 and value):
                cell.setForeground(QColor("#bb4716"))
            if value in {"合计", "运行中"}:
                cell.setForeground(QColor("#1268b5"))
            table.setItem(index, column, cell)


def _panel():
    box = QFrame()
    box.setObjectName("mtbfCard")
    box.setStyleSheet("QFrame#mtbfCard {background:white;border:1px solid #dce4ef;border-radius:10px;}")
    layout = QVBoxLayout(box)
    layout.setContentsMargins(14, 10, 14, 10)
    layout.setSpacing(6)
    return box, layout


def _section(title):
    label = _label(title)
    label.setStyleSheet("color:#172b47;font-size:16px;font-weight:700")
    return label


class MtbfPanel(QWidget):
    """``request(action, payload, callback)`` runs in the background and returns False when busy.

    ``robot()`` gives the connected real robot's station context or None; ``online()`` tells
    whether a research session is valid (otherwise only the robot and this desktop are synced).
    """

    def __init__(self, request, robot, online, parent=None):
        super().__init__(parent)
        self._request, self._robot, self._online = request, robot, online
        self._available = True
        self.result_dialog = None
        self._paused = None
        self._follow_segment = None
        self._next_watch = 0
        self._identity = {}
        self._source = None
        self._source_generation = 0
        self._watching = False
        self._confirming = False
        self.marker_pending = False
        self._marker_robot = None
        self._transfer = None
        self._history_offset = self._history_total = 0
        self._incident_rows = []
        self._live = None
        self.view = None
        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(5)
        viewport = QScrollArea()
        viewport.setFrameShape(QFrame.NoFrame)
        viewport.setWidgetResizable(True)
        content = QWidget()
        content.setObjectName("mtbfWorkspace")
        content.setStyleSheet("QWidget#mtbfWorkspace{background:#f3f6fa;}")
        viewport.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(9)
        setup, setup_layout = _panel()
        layout.addWidget(setup)
        self._next_sync = 0
        self._last_receipt = 0
        self.current = _label("当前没有运行段", "cardTitle")
        self.current.setAccessibleName("MTBF当前运行段")
        self.current.setStyleSheet("color:#172c47;font-size:16px;font-weight:700;padding:4px")
        self.current.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        shell.addWidget(self.current)
        connection_row = QHBoxLayout()
        self.connection = _label()
        self.connection.setAccessibleName("MTBF机器人连接")
        self.connection.setStyleSheet("color:#25537a;font-size:14px;font-weight:600")
        connection_row.addWidget(self.connection, 2)
        self.action_progress = _label()
        self.action_progress.setStyleSheet("color:#134c9a;background:#edf4ff;font-size:14px;"
                                           "font-weight:600;padding:6px 12px;border-radius:6px")
        self.action_progress.setAccessibleName("当前动作累计与计划")
        self.action_progress.hide()
        connection_row.addWidget(self.action_progress)
        self.status = _label("接入实机后自动识别 SN")
        self.status.setStyleSheet("color:#3e5e75;font-size:14px")
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        connection_row.addWidget(self.status, 3)
        setup_layout.addLayout(connection_row)
        self.options = QWidget()
        self.options.hide()
        form = QHBoxLayout(self.options)
        form.setContentsMargins(0, 4, 0, 0)
        self.plan = QComboBox()
        self.plan.setEditable(True)
        self.plan.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.plan.setAccessibleName("MTBF计划样品")
        # The label may include a long display name in addition to the 64-character ID.
        self.plan.lineEdit().setMaxLength(1024)
        self.plan.lineEdit().setPlaceholderText("选择计划样品或填写已有编号")
        self.mode = QComboBox()
        self.mode.setAccessibleName("测试类型")
        self.mode.addItem("日常测试", "daily")
        self.mode.addItem("MTBF 测试", "mtbf")
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.plan.hide()
        self.plan.setMinimumWidth(250)
        self.plan.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        choices = QHBoxLayout()
        choices.addWidget(_section("测试类型"))
        choices.addWidget(self.mode)
        choices.addWidget(self.plan, 2)
        self.summary = _label()
        self.summary.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        choices.addWidget(self.summary, 3)
        shell.addLayout(choices)
        self.plan.currentIndexChanged.connect(lambda _index: self.refresh())
        self.plan.lineEdit().editingFinished.connect(self._plan_typed)
        self.action = QComboBox()
        self.action.setAccessibleName("MTBF动作")
        for code, label in ACTIONS.items():
            self.action.addItem(label, code)
        self.scene = QLineEdit()
        self.scene.setAccessibleName("MTBF场景")
        self.scene.setMaxLength(200)
        self.scene.setPlaceholderText("场景（人工填写，例如 室内平地、户外坡道）")
        self.sn = QLineEdit()
        self.sn.setMaxLength(96)
        self.sn.setAccessibleName("MTBF机器人SN")
        self.sn.setPlaceholderText("未绑定时手填")
        self.plan.lineEdit().textEdited.connect(lambda _: self.sn.clear() if not self._identity.get("sn") else None)
        self.operator = QLineEdit()
        self.operator.setAccessibleName("MTBF执行人")
        self.operator.setMaxLength(64)
        self.operator.setPlaceholderText("默认使用研发登录人")
        for title, widget, weight in (("整机 SN", self.sn, 2),
                                      ("测试场景", self.scene, 3), ("执行人", self.operator, 2)):
            field = QVBoxLayout()
            field.setSpacing(4)
            field.addWidget(_label(title))
            field.addWidget(widget)
            form.addLayout(field, weight)
        setup_layout.addWidget(self.options)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("开始记录")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self.start)
        self.end_button = QPushButton("结束记录")
        self.end_button.clicked.connect(lambda: self.finish("normal"))
        self.end_button.setToolTip("请先在机器人端停止推理，再结束采集。填表时不计时。")
        self.pause_button = QPushButton("暂停记录")
        self.pause_button.setToolTip("换电、休息或维修时结束当前段，继续记录会开启新段。")
        self.pause_button.clicked.connect(lambda: self.finish("normal", pause=True))
        self.interrupt_button = QPushButton("策略中断")
        self.interrupt_button.setToolTip("请先在机器人端停止推理，再点击结束本段采集并登记。")
        self.interrupt_button.clicked.connect(lambda: self.finish("interrupted"))
        self.sync_button = QPushButton("立即同步")
        self.sync_button.clicked.connect(self.sync)
        self.more = QPushButton("更多设置")
        self.more.setCheckable(True)
        self.more.toggled.connect(self.options.setVisible)
        self.more.toggled.connect(lambda opened: self.more.setText("收起设置" if opened else "更多设置"))
        self.mark_button = QPushButton("标记摔倒")
        self.mark_button.setToolTip("保留采集端已有缓存，继续采集约 60 秒。不会停止机器人或判定故障。")
        self.mark_button.clicked.connect(self.mark)
        buttons.addWidget(_section("测试动作"))
        self.action.setMinimumWidth(110)
        buttons.addWidget(self.action)
        self.action.activated.connect(self._switch_action)
        self.action.setToolTip("记录中切换动作将直接结束前一段，开始记录新动作。24 轴特技使用 UFO，28 轴不适用。")
        buttons.addSpacing(8)
        for widget, bg, fg, border in (
                (self.interrupt_button, "#fff", "#335172", "#bdcede"),
                (self.mark_button, "#fff5ed", "#ae390d", "#f1b492"),
                (self.more, "#fff", "#335172", "#bdcede"),
                (self.sync_button, "#edf4ff", "#155acf", "#aec8ef")):
            widget.setStyleSheet(f"QPushButton{{color:{fg};background:{bg};border:1px solid {border};"
                                 "border-radius:6px;padding:9px 16px;font-size:14px;font-weight:600;}"
                                 "QPushButton:disabled{background:#f1f4f8;color:#94a4b6;border-color:#dae2eb;}"
                                 "QPushButton:pressed{background:#d9e7f6;}")
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.pause_button)
        buttons.addWidget(self.end_button)
        buttons.addStretch()
        buttons.addWidget(self.interrupt_button)
        buttons.addWidget(self.mark_button)
        buttons.addSpacing(12)
        buttons.addWidget(self.sync_button)
        buttons.addWidget(self.more)
        shell.addLayout(buttons)
        shell.addWidget(_label(NOTICE))
        shell.addWidget(viewport, 1)
        self.evidence = _label()
        self.evidence.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.evidence.setStyleSheet("color:#67420b;background:#fff6df;border-radius:6px;padding:7px")
        self.evidence.hide()
        self.save_incident = QPushButton("下载取证包")
        self.save_incident.hide()
        self.save_incident.clicked.connect(lambda: self.save_copy(True))
        incident, incident_layout = _panel()
        incident_heading = QHBoxLayout()
        incident_heading.addWidget(_section("事件取证"))
        incident_heading.addStretch()
        self.incident_state = _label("未读取取证状态")
        self.incident_state.setStyleSheet("font-size:13px;color:#536783;")
        incident_heading.addWidget(self.incident_state)
        incident_layout.addLayout(incident_heading)
        evidence_row = QHBoxLayout()
        self.incident_hint = _label("标记摔倒会保存记录前后的可用数据。标记后同步，核对时间覆盖和缺口。")
        self.incident_hint.setStyleSheet("font-size:14px;color:#506784;padding:5px 0;")
        incident_layout.addWidget(self.incident_hint)
        incident_layout.addWidget(self.evidence)
        self.history = QComboBox()
        self.history.setAccessibleName("已保存取证包")
        self.history.setMaximumWidth(215)
        self.history.hide()
        self.history.currentIndexChanged.connect(lambda _: self._show_incident())
        self.history_prev = QPushButton("较新")
        self.history_next = QPushButton("较早")
        self.history_prev.clicked.connect(lambda: self._history_page(-50))
        self.history_next.clicked.connect(lambda: self._history_page(50))
        evidence_row.addWidget(self.history_prev)
        evidence_row.addWidget(self.history)
        evidence_row.addWidget(self.history_next)
        evidence_row.addStretch()
        incident_layout.addLayout(evidence_row)
        self.coverage = _label()
        self.coverage.setStyleSheet("font-size:14px;color:#244268;font-weight:600;")
        self.coverage.hide()
        incident_layout.addWidget(self.coverage)
        incident_layout.addStretch()
        incident_layout.addWidget(self.save_incident)
        incident_layout.addWidget(_label("取证包仅在设备与本机间保存，标记须人工核实。"))
        self.receipt = _label()
        self.receipt.hide()
        self.receipt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        receipts = QHBoxLayout()
        receipts.addWidget(self.receipt, 2)
        self.mark_receipt = _label()
        self.mark_receipt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.mark_receipt.hide()
        receipts.addWidget(self.mark_receipt, 2)
        self.pending = QComboBox()
        self.pending.setAccessibleName("待补传机器人")
        self.pending.hide()
        self.resend = QPushButton("补传所选运行事件")
        self.resend.hide()
        self.resend.clicked.connect(self._resend)
        self.clear_intent = QPushButton("核对未确认的开始请求")
        self.clear_intent.hide()
        self.clear_intent.clicked.connect(self._clear_start)
        for widget in (self.pending, self.resend, self.clear_intent):
            receipts.addWidget(widget)
        layout.addLayout(receipts)
        self.warnings = _label()
        self.warnings.setAccessibleName("MTBF提示")
        self.warnings.setStyleSheet("color:#a52625")
        self.warnings.hide()
        layout.addWidget(self.warnings)
        measurements, measurement_layout = _panel()
        metrics = QHBoxLayout()
        metrics.setSpacing(4)
        self.readings = []
        for label in ("电机最高温", "MOS 最高温", "最低电量", "最低电压", "摘要异常", "缺失率", "采样数"):
            metric = QVBoxLayout()
            metric.setSpacing(0)
            title = _label(label)
            title.setStyleSheet("background:white;color:#56718c;font-size:13px;padding:8px 12px 1px;"
                                "border-top-left-radius:7px;border-top-right-radius:7px")
            number = _label("—")
            number.setWordWrap(False)
            number.setStyleSheet("background:white;color:#143c60;font-size:19px;font-weight:700;"
                                 "padding:0 12px 9px;border-bottom-left-radius:7px;border-bottom-right-radius:7px")
            number.setAccessibleName(label)
            metric.addWidget(title)
            metric.addWidget(number)
            metrics.addLayout(metric, 1)
            self.readings.append(number)
        measurement_layout.addLayout(metrics)
        layout.addWidget(measurements)
        self.key = _label(key_text(None))
        self.key.setAccessibleName("MTBF最新关键数据")
        self.key.setStyleSheet("color:#174969;background:#e6f1fb;font-size:14px;padding:12px;border-radius:7px")
        plot_box, plot_layout = _panel()
        self.chart = CheckpointChart()
        plot_header = QHBoxLayout()
        self.trend_heading = _section("运行段趋势")
        plot_header.addWidget(self.trend_heading, 1)
        self.trend_mode = QComboBox()
        self.trend_mode.setAccessibleName("运行段趋势指标")
        self.trend_mode.addItems(["温度", "电量", "缺失率"])
        self.trend_mode.currentIndexChanged.connect(self.chart.select)
        plot_header.addWidget(self.trend_mode)
        plot_layout.addLayout(plot_header)
        plot_layout.addWidget(self.chart, 1)
        self.chart_caption = _label("")
        plot_layout.addWidget(self.chart_caption)
        plot_row = QHBoxLayout()
        plot_row.setSpacing(10)
        plot_row.addWidget(plot_box, 6)
        plot_row.addWidget(incident, 4)
        layout.addWidget(self.key)
        self.progress = _table(("动作", "累计 h", "计划 h", "完成率", "今日"), "MTBF各动作累计与计划")
        self.segments = _table(("开始", "动作", "场景", "时长", "状态", "日志数"), "MTBF近期运行段")
        self.segments.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        for column in (1, 4, 5):
            self.segments.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.segments.horizontalHeader().setMinimumSectionSize(68)
        self.segments.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.segments.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.save_run = QPushButton("下载所选段原始数据")
        self.save_run.clicked.connect(lambda: self.save_copy(False))
        self.save_run.setStyleSheet("QPushButton {background:#fff;color:#225b9f;border:1px solid #bfd0e5;"
                                    "border-radius:5px;padding:5px 12px;font-size:13px;}"
                                    "QPushButton:disabled{color:#7287a0;background:#eef3f9;}")
        self.segments.itemSelectionChanged.connect(self._selection_changed)
        self.previous_page = QPushButton("上一页")
        self.next_page = QPushButton("下一页")
        self.report_button = QPushButton("补登记")
        self.report_button.clicked.connect(lambda: self._report(self._selection()))
        self.details_button = QPushButton("事件详情")
        self.details_button.clicked.connect(self.details)
        self.previous_page.clicked.connect(lambda: self._page(-20))
        self.next_page.clicked.connect(lambda: self._page(20))
        self.progress_heading = None
        tables = QHBoxLayout()
        tables.setSpacing(16)
        for title, table, width in (("近期运行段", self.segments, 7), ("动作累计", self.progress, 4)):
            card, column = _panel()
            table.verticalHeader().setDefaultSectionSize(26)
            table.setMinimumHeight(194)
            heading = _label(title)
            heading.setStyleSheet("color:#153555;font-size:16px;font-weight:700;padding:6px 0")
            titles = QHBoxLayout()
            titles.addWidget(heading)
            titles.addStretch()
            if table == self.segments:
                self.segment_heading = heading
                for widget in (self.previous_page, self.next_page, self.report_button, self.details_button, self.save_run):
                    titles.addWidget(widget)
            else:
                heading.setWordWrap(False)
                self.progress_heading = heading
            column.addLayout(titles)
            column.addWidget(table, 1)
            tables.addWidget(card, width)
        self.flow_bar=QWidget()
        bar=QHBoxLayout(self.flow_bar)
        bar.setContentsMargins(0,0,0,0)
        self.assign_button=QPushButton("确认策略与动作")
        self.assign_button.clicked.connect(lambda: self._follow_up("assign"))
        self.repair_button=QPushButton("登记维修")
        self.repair_button.clicked.connect(lambda: self._follow_up("repair"))
        self.retest_button=QPushButton("关联复测")
        self.retest_button.clicked.connect(lambda: self._follow_up("retest"))
        self._shown_conflicts=set()
        self._compare_dialog=None
        self.conflict_button=QPushButton("处理冲突")
        self.conflict_button.clicked.connect(lambda: self._show_conflict())
        self.conflict_button.hide()
        bar.addWidget(self.conflict_button)
        self.official=_label("")
        for button in (self.assign_button,self.repair_button,self.retest_button):
            bar.addWidget(button)
        bar.addWidget(self.official,1)
        layout.addWidget(self.flow_bar)
        layout.addLayout(tables, 4)
        layout.addLayout(plot_row)
        self._show_metrics(None, False)
        self.plan.editTextChanged.connect(lambda _: self._update_buttons())
        self.action.currentIndexChanged.connect(self._highlight_action)
        self._stopped = False
        self._sync_after_save = QTimer(self)
        self._sync_after_save.setSingleShot(True)
        self._sync_after_save.timeout.connect(self.sync)
        self._conflict_prompt = QTimer(self)
        self._conflict_prompt.setSingleShot(True)
        self._conflict_prompt.timeout.connect(lambda: self._show_conflict(True))
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.tick()

    def shutdown(self):
        # close() can precede deferred deletion and a final round of Qt events.
        self._stopped = True
        self._source_generation += 1
        self.timer.stop()
        self._sync_after_save.stop()
        self._conflict_prompt.stop()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def reset_account(self):
        self._sync_after_save.stop()
        self._conflict_prompt.stop()
        self._source_generation += 1
        self._shown_conflicts.clear()
        self.conflict_button.hide()
        self._source = None
        self._identity = {}
        self._set_mode("daily")
        self._paused = self._follow_segment = None
        self._watching = False
        self.summary.clear()
        self.more.setChecked(False)
        self.view = self._live = None
        self._fill_plans([])
        self.plan.clearEditText()
        self.operator.clear()
        self.scene.clear()
        self.sn.clear()
        self._transfer = None
        self.receipt.clear()
        self.official.clear()
        self.warnings.clear()
        self.segment_heading.setText("运行段 · 0")
        self.progress_heading.setText("动作累计")
        self.progress_heading.setToolTip("")
        self.action_progress.hide()
        self.sn.setReadOnly(False)
        self.receipt.hide()
        self.warnings.hide()
        self.pending.clear()
        self.status.setText("账号已变更，等待自动同步")
        for table in (self.progress, self.segments):
            table.setRowCount(0)
        self._show_metrics(None, False)
        self._marker_robot = None
        self.mark_receipt.clear()
        self._fill_history([], 0)
        self.current.setToolTip("")
        for dialog in self.findChildren(QDialog):
            dialog.reject()
        self.tick()

    def set_available(self, enabled):
        self._available = bool(enabled)
        if self.result_dialog:
            self.result_dialog.save.setEnabled(self._available)
            self.result_dialog.later.setEnabled(self._available)
            if enabled and self.result_dialog.message.text() == "正在保存…":
                self.result_dialog.message.setText("未收到保存回执。请核对主窗口提示后重试，输入已保留。")
        if enabled and self._transfer:
            self._transfer = None
            self.receipt.setText("未确认保存。传输中断时可重新点击同一份文件，自动核验并继续下载。")
        self._update_buttons()

    def _automatic(self):
        # Automatic identification verifies the device, never chooses the plan.
        return bool(self._identity.get("sn") or self._identity.get("conflict")
                    or not self.selected_plan() and not self.sn.text().strip())

    def _set_mode(self, mode):
        self.mode.blockSignals(True)
        self.mode.setCurrentIndex(self.mode.findData(mode))
        self.mode.blockSignals(False)
        self.plan.setVisible(mode == "mtbf")

    def _mode_changed(self):
        self._paused = None
        self.plan.setVisible(self.mode.currentData() == "mtbf")
        self.plan.clearEditText()
        self.summary.clear()
        self._update_buttons()
        if self._available:
            self.sync()

    def selected_plan(self):
        if self.mode.currentData() == "daily":
            return ""
        value = self.plan.currentText().strip()
        index = self.plan.currentIndex()
        if index >= 0 and value == self.plan.itemText(index).strip():
            return self.plan.itemData(index) or value
        return value

    def _payload(self, **extra):
        return {"robot": self._robot(), "plan_code": self.selected_plan(),
                "recording_mode": self.mode.currentData(), **extra}

    def _run_request(self, operation, **values):
        payload = self._payload(**values)
        if self._follow_segment:
            payload["follow_segment"] = self._follow_segment
        if payload["robot"] and self._automatic():
            payload.update(automatic=True, sn=self._identity.get("sn") or "")
        generation = self._source_generation

        def done(value):
            if generation != self._source_generation or payload["robot"] != self._robot():
                return
            if value.get("still_running"):
                self._next_watch = time.monotonic() + 5
                return
            if operation == "mtbf_view" and self.view and value.get("mtbf"):
                # Local paging cannot refresh a live receipt, change the recording identity
                # or replace incident data. Only replace the history slice.
                page = value["mtbf"]
                fields = ("segments", "total", "offset", "checkpoint_series")
                value = {"mtbf": {**self.view, **{key: page[key] for key in fields if key in page}}}
                self.show_view(value, history_only=True)
            else:
                if operation == "mtbf_start" and (value.get("run") or {}).get("segment_id"):
                    self._follow_segment = value["run"]["segment_id"]
                    self._paused = None
                if operation == "mtbf_end" and values.get("pause") and (value.get("run") or {}).get("state") == "sealed":
                    self._paused = values["segment_id"]
                self.show_view(value)

        # The window serializes requests. Recover from an ambiguous result with a read only.
        if values.get("watch"):
            self._next_watch = time.monotonic() + 10
        elif operation != "mtbf_view":
            self._next_sync = time.monotonic() + 12
        if not self._request(operation, payload, done):
            self._next_sync = time.monotonic() + 2
            return False
        return True

    def _current(self):
        current = (self.view or {}).get("current")
        robot = self._robot()
        if (self._identity.get("conflict") or (self._identity and self._source != robot)
                or not current or current.get("state") != "running" or not robot
                or self.view.get("robot_id") != robot["robot_id"] or not self.view.get("connected")
                or not self._live or time.monotonic() - self._last_receipt > 90
                or current.get("robot_id") != robot["robot_id"] or current.get("source_kind") != "ros2"
                or (mtbf_result.DAILY if self.mode.currentData() == "daily" else self.selected_plan()) != current.get("plan_code")
                or (current.get("sn") or "") != self.sn.text().strip()
                or ((self.view.get("plan") or {}).get("serial_number") or current.get("sn")) != current.get("sn")):
            return None
        return current

    def refresh(self):
        """Read the attached device on entry, otherwise browse local history."""
        robot = self._robot()
        self._observe_source(robot)
        if robot and (self._automatic() or self._watching):
            return self.sync()
        return self._request("mtbf_view", self._payload(), self.show_view)

    def _plan_typed(self):
        if self.selected_plan() != ((self.view or {}).get("plan_code") or "") and self._available:
            self.refresh()

    def _confirm(self, title, message):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(message)
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        self._confirming = True
        try:
            return dialog.exec() == QMessageBox.StandardButton.Yes
        finally:
            self._confirming = False

    def _page(self, delta):
        offset = max(0, (self.view or {}).get("offset", 0) + delta)
        if self._identity.get("sn"):
            return self._run_request("mtbf_view", offset=offset)
        return self._request("mtbf_view", self._payload(offset=offset), self.show_view)

    def _clear_start(self):
        pending = (self.view or {}).get("pending_start")
        if (not self._available or not pending or pending["robot_id"] != (self._robot() or {}).get("robot_id")
                or not self._confirm("核对上次请求", f"运行段 {pending['segment_id']}\n计划 {_plan_name(pending['plan_code'])} · "
                                     f"SN {pending['sn'] or '未登记'}\n仅在设备确认没有该段且无活动记录时，"
                                     "清除本次未确认的开始请求。不会删除运行记录。")):
            return False
        if pending["robot_id"] != (self._robot() or {}).get("robot_id"):
            return False
        return self._request("mtbf_clear_start", self._payload(segment_id=pending["segment_id"]), self.show_view)

    def _resend(self):
        view = self.view or {}
        robot_id = self.pending.currentData()
        plan = view.get("plan") or {}
        sn = plan.get("serial_number")
        if (not self._available or self._robot() or not self._online() or not robot_id or not sn
                or not view.get("can_upload") or plan.get("editable") is not True
                or plan.get("plan_code") != self.selected_plan()):
            return False
        dialog = QDialog(self)
        dialog.setWindowTitle("选择本机已结束的运行段")
        dialog.resize(700, 410)
        layout = QVBoxLayout(dialog)
        layout.addWidget(_label(f"{robot_id} · 计划 {self.selected_plan()} · SN {sn}\n"
                                f"研发平台 {view.get('target') or '当前会话'}\n"
                                "只补传勾选运行段的待确认事件。不会上传取证包、原始文件或正式归档。"))
        choices = QListWidget()
        for group in view.get("pending_runs", []):
            if group["robot_id"] != robot_id:
                continue
            reason = group["reason"] or group["rejected"] or "待同步"
            item = QListWidgetItem(f"{_local_time(group['at'])} · SN {group['sn'] or '未登记'} · "
                                   f"{group['station'] or '工位未登记'} · {group['count']} 条 · {reason}\n"
                                   f"{group['segment_id']}")
            item.setData(Qt.ItemDataRole.UserRole, group)
            item.setCheckState(Qt.CheckState.Unchecked)
            if group["reason"]:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            choices.addItem(item)
        layout.addWidget(choices)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.button(QDialogButtonBox.StandardButton.Ok).setText("补传勾选运行段")
        actions.accepted.connect(dialog.accept)
        actions.rejected.connect(dialog.reject)
        layout.addWidget(actions)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        selected = [choices.item(i).data(Qt.ItemDataRole.UserRole) for i in range(choices.count())
                    if choices.item(i).checkState() == Qt.CheckState.Checked]
        if not selected:
            self.status.setText("未勾选可补传运行段，没有发送任何事件。")
            return False
        if view is not self.view or self._robot() or plan["plan_code"] != self.selected_plan():
            return False
        return self._request("mtbf_resend", self._payload(robot_id=robot_id, sn=sn,
                             segments={s["segment_id"]: s["digest"] for s in selected}), self.show_view)

    def _show_conflict(self,automatic=False):
        conflicts=((self.view or {}).get("workflow") or {}).get("conflicts",[])
        if self._compare_dialog or not self.isVisible() or not conflicts or self._confirming or self.result_dialog:
            return
        conflict=next((c for c in conflicts if c["conflict_id"] not in self._shown_conflicts),None)
        if conflict is None:
            if automatic:
                return
            conflict=conflicts[0]
        self._shown_conflicts.add(conflict["conflict_id"])
        def submit(decision,reason):
            if conflict not in ((self.view or {}).get("workflow") or {}).get("conflicts",[]):
                return False
            target={k:conflict[k] for k in ("plan_code","robot_id","sn","segment_id","end_event","conflict_id")}
            return self._request("mtbf_resolve",dict(target,decision=decision,reason=reason),
                                 lambda _: self._sync_after_save.start(0))
        dialog=desktop_mtbf_flow.compare(self,conflict,submit)
        self._compare_dialog=dialog
        dialog.finished.connect(lambda _: setattr(self,"_compare_dialog",None))

    def _follow_up(self,kind):
        row=self._selection()
        if not row or not row.get("end_event"):
            return
        target={k:row[k] for k in ("robot_id","plan_code","sn","segment_id","event_digest","previous")}
        def submit(op,actor,data):
            return self._request("mtbf_flow", {**target,"actor":actor,"kind":op,"data":data},
                                 lambda _: self._flow_saved())
        task=self.view.get("offline_task") or {}
        choices=[r for r in self.view.get("retest_choices",[]) if r["segment_id"] not in task.get("ids",())]
        self._edit_dialog=desktop_mtbf_flow.follow(self,row,kind,choices,submit)

    def _flow_saved(self):
        self.receipt.setText("登记已保存在本机，研发同步以平台回执为准")
        self.receipt.show()
        self._sync_after_save.start(0)

    def _task_op(self,op):
        task=(self.view or {}).get("offline_task")
        if not self._available or not task or not self._robot():
            return False
        extra = {}
        if op=="take":
            view = self.view
            self._confirming = True
            try:
                extra = desktop_mtbf_flow.confirm_take(
                    self, task, view["task_rows"], self.operator.text().strip() or task["run"].get("operator", "")
                )
            finally:
                self._confirming = False
            if not extra or view is not self.view or not self._robot():
                return False
        return self._run_request("mtbf_task",task_op=op,task_id=task["ids"][0],
                                 last_id=task["ids"][-1],action=self.action.currentData(),**extra)

    def _report(self, row):
        if self.result_dialog or not mtbf_result.can_report(row):
            return
        target = {key: row[key] for key in ("robot_id", "plan_code", "sn", "segment_id", "event_digest")}

        def submit(answer):
            return self._request("mtbf_result", {**target, "answer": answer}, saved)

        def saved(value):
            if self.result_dialog is dialog and value.get("answer"):
                dialog.accept()
                self.status.setText("本段问题登记已保存，可在事件详情查看。")
                for index, item in enumerate((self.view or {}).get("segments", ())):
                    if item["segment_id"] == target["segment_id"]:
                        answer = value["answer"]
                        if item.get("in_summary") and item.get("has_issue") is None and answer["has_issue"]:
                            self.view["summary"]["issues"] += 1
                            self.view["summary"]["repairs"] += int(answer["repair"])
                            self._show_summary(self.view)
                        item["has_issue"] = answer["has_issue"]
                        self.segments.item(index, 4).setText(self._state_text(item))
                self._update_buttons()
                self._next_sync = 0
                self._sync_after_save.start(0)

        dialog = self.result_dialog = ResultDialog(row, clock(row["duration_seconds"]), submit, self)
        dialog.finished.connect(lambda _: setattr(self, "result_dialog", None))
        dialog.save.setEnabled(self._available)
        dialog.open()

    @staticmethod
    def _state_text(row):
        answer = row.get("has_issue")
        label = row["state_label"]
        if row.get("workflow_state") in ("待维修","待复测","复测通过"):
            return row["workflow_state"]+(" · 待同步" if row["pending_flow"] else "")
        if answer is not None:
            return label + (" · 有问题" if answer else " · 无问题")
        if row.get("state") in {"interrupted", "fault"} and mtbf_result.can_report(row):
            return label + " · 未登记"
        return label

    def _selection_changed(self):
        self._update_buttons()
        selected = self._selection()
        self._show_metrics(selected or (self.view or {}).get("latest"), bool(selected))

    def details(self):
        selected = self._selection()
        if not self._available or not selected:
            return False
        return self._request("mtbf_details", {"robot": self._robot(), "plan_code": selected["plan_code"],
                              "segment_id": selected["segment_id"]}, self._show_details)

    def _show_details(self, result):
        data = result["details"]
        s = data["segment"]
        lines = [f"机器人 {s['robot_id']} · SN {s['sn'] or '未登记'} · 计划 {_plan_name(s['plan_code'])}",
                 f"段号 {s['segment_id']} · {s['source_kind']}",
                 f"{s['started_at']} → {s['ended_at'] or '未结束'} · {clock(s['duration_seconds'])}",
                 f"{s['operator'] or '未填执行人'} · {s['station'] or '未填工位'} · {s['scene']}",
                 key_text(s.get("key")), *s.get("issues", []),
                 f"故障日志与标记 {s['fault_count']} 条，含疑似摔倒标记 {s['marker_count']} 条。未经核实，不计作正式故障。",
                 "采集端同源高等级日志可能限频。标记与事件回执不表示原始证据已上传。",
                 "登记、维修与复测均按原段结束事件关联。"]
        for event in data.get("history",[]):
            what={"piece":"离线分段","assign":"策略确认","report":"问题登记","repair":"维修","retest":"复测"}[event["kind"]]
            fields=event["data"]
            text={"piece":lambda: f"任务 {fields['task_id']} · 第 {fields['ordinal']} 段 · {fields['policy'] or '策略待确认'}",
                  "assign":lambda:fields["policy"]+" · "+ACTIONS[fields["action"]],
                  "report":lambda:("无问题" if not fields["has_issue"] else
                                   fields["cause"]+" · "+fields["phenomenon"]+" · "+fields["log"]),
                  "repair":lambda:fields["note"],
                  "retest":lambda:("通过" if fields["passed"] else "不通过")+" · "+fields["test_id"]+" · "+fields["note"]}[event["kind"]]()
            lines.append(f"{what} · {event['actor']} · {event['at']} · {'已同步' if event['synced'] else '待同步'}\n{text}")
        if s.get("end_fault"):
            lines.append("结束原因 · " + ("推理暂停" if s["end_fault"] == "inference_paused" else s["end_fault"]))
        answer = data.get("answer")
        if answer:
            lines.append(f"本机登记于 {answer['saved_at']} · " + ("存在问题" if answer["has_issue"] else "不存在问题"))
            if answer["has_issue"]:
                lines.extend(["问题原因 · " + answer["cause"], "故障现象 · " + answer["phenomenon"],
                              "故障日志 · " + (answer["log"] or "未提供"),
                              "需要维修 · " + ("是" if answer["repair"] else "否")])
        for event in data["faults"]:
            lines.append(f"\n{event['at']} · +{clock(event['seconds'])} · {event['source']} · "
                         f"{event['delivery']}\n{event['message']}\n事件 {event['event_id']}")
        for identifier, digest, at, path in data["copies"]:
            lines.append(f"\n本机保存回执 {at} · {identifier}\n{path}\nSHA256 {digest}")
        dialog = QDialog(self)
        dialog.setWindowTitle("运行段与故障线索")
        dialog.resize(760, 500)
        layout = QVBoxLayout(dialog)
        body = QPlainTextEdit()
        body.setReadOnly(True)
        body.setPlainText("\n".join(lines))
        layout.addWidget(body)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    def marker_result(self, robot_id, pressed, result):
        self._marker_robot = robot_id
        if result.get("diagnostic"):
            text = f"标记未确认，请同步核对（诊断编号 {result['diagnostic']}）"
        else:
            anchor = result.get("last_marker") or result
            at = datetime.fromtimestamp(anchor["at_ns"] / 1e9).strftime("%H:%M:%S") if anchor.get("at_ns") else "未提供"
            text = f"设备接受 {at} · 取证 {result['incident_id']} · 待同步核实"
        self.mark_receipt.setText(f"{robot_id} · 按下 {pressed} · {text}")
        self.mark_receipt.show()

    def _history_page(self, delta):
        robot = self._robot()
        if not self._available or not robot or robot["robot_id"] != (self.view or {}).get("robot_id"):
            return False
        return self._request("mtbf_history", self._payload(offset=max(0, self._history_offset + delta)),
                             self._history_result)

    def _history_result(self, value):
        page = value["history"]
        if (page["robot_id"] != (self._robot() or {}).get("robot_id")
                or page["robot_id"] != (self.view or {}).get("robot_id")):
            return
        self._fill_history(page["items"], page["total"], page["offset"])

    def _fill_history(self, rows, total, offset=0):
        self._history_offset = offset
        self._history_total = total
        self._incident_rows = []
        self.history.blockSignals(True)
        self.history.clear()
        seen = set()
        for row in rows:
            identifier = row.get("incident_id")
            if not identifier or identifier in seen or row.get("robot_id") != (self.view or {}).get("robot_id"):
                continue
            seen.add(identifier)
            self._incident_rows.append(row)
            stamp = datetime.fromtimestamp(row["at_ns"] / 1e9).strftime("%m-%d %H:%M:%S") if row.get("at_ns") else ""
            self.history.addItem(f"{stamp} · {identifier[:8]}")
        self.history.blockSignals(False)
        self.history.setVisible(self.history.count() > 0)
        self.history.setToolTip(f"设备已保存 {total} 份 · 第 {1+offset//50} 页")
        self._show_incident()
        self._update_buttons()

    def _selected_incident(self):
        index = self.history.currentIndex()
        return self._incident_rows[index] if 0 <= index < len(self._incident_rows) else {}

    def _show_incident(self):
        view = self.view or {}
        status = view.get("incident") or {}
        incident = self._selected_incident() or ({} if self._history_offset else status)
        states = {"collecting": "采集中，稍后同步查看", "saving": "正在写入机器人", "sealed": "已保存在机器人",
                  "interrupted": "采集中断，已保留部分数据", "failed": "保存失败"}
        labels = []
        if status.get("worker_alive") is False:
            labels.append("缓存不可用 · " + (status.get("worker_error") or "工作线程未运行"))
        elif status.get("worker_alive"):
            labels.append(f"可回溯约 {status.get('buffered_seconds', 0):.1f} 秒 · "
                          f"队列 {status.get('queue_depth', 0)} · 本次启动丢样 {status.get('dropped_since_start', 0)}")
        if status.get("trigger_failures"):
            labels.append(f"标记未成功 {status['trigger_failures']} 次")
        if status.get("recovery_failures"):
            labels.append(f"{status['recovery_failures']} 份历史包无法恢复")
        self.coverage.hide()
        self.coverage.clear()
        self.incident_state.setText("未读取取证状态" if not status else "暂无标记")
        if incident.get("incident_id"):
            self.incident_state.setText("疑似摔倒 · 待核实")
            labels.append(states.get(incident.get("state"), "状态待核对"))
            if incident.get("error"):
                labels.append(str(incident["error"])[:160])
            if incident.get("sha256") and incident.get("at_ns"):
                before = incident.get("captured_before_seconds", 0)
                after = max(0, ((incident.get("last_sample_ns") or 0) - incident.get("monotonic_ns", 0)) / 1e9)
                self.coverage.setText(f"标记前 {before:.1f} 秒  /  后 {after:.1f} 秒 · 标记 {incident.get('marker_count', 1)} 次")
                self.coverage.show()
                if incident.get("post_truncated") or incident.get("window_drops") or incident.get("window_evictions"):
                    labels.append("本窗口不完整")
        self.incident_hint.setVisible(not labels)
        self.evidence.setText(" · ".join(labels))
        self.evidence.setVisible(bool(labels))
        self.save_incident.setVisible(bool(incident.get("sha256") and incident.get("bytes")))
        info = [str(incident.get("filename") or ""), str(incident.get("sha256") or ""),
                str(incident.get("incident_id") or ""), str(status.get("trigger_error") or ""),
                "自动标记仅识别指定推理节点中 fell 或 摔倒 日志，需人工核实。"]
        for channel, stats in (incident.get("coverage") or {}).items():
            info.append(f"{channel} · {stats['count']} 个样本 · 最大间隔 {stats['gap_ms']} ms")
        self.evidence.setToolTip("\n".join(info))

    def _selection(self):
        rows = (self.view or {}).get("segments") or []
        selection = self.segments.selectionModel().selectedRows()
        index = selection[0].row() if selection else -1
        return rows[index] if 0 <= index < len(rows) else {}

    def save_copy(self, incident):
        item = self._selected_incident() if incident else self._selection()
        raw = item if incident else (item or {}).get("raw")
        robot = self._robot()
        if (not self._available or not raw or not raw.get("sha256") or not raw.get("bytes")
                or not robot or item.get("robot_id") != robot["robot_id"]):
            return False
        from .mtbf_sync import partial_name

        identifier = item["incident_id" if incident else "segment_id"]
        partial = partial_name(robot["robot_id"], identifier, "incident" if incident else "run",
                               raw["sha256"], raw["bytes"])
        path = Path(robot["station_token_file"]).parent / "mtbf-evidence" / partial
        self._transfer = (path, raw["bytes"], robot["robot_id"], time.monotonic(), None)
        self.receipt.setText(f"准备下载 {identifier} · {raw['bytes'] / 1048576:.2f} MiB")
        self.receipt.show()
        started = self._request("mtbf_save", self._payload(
            copy_kind="incident" if incident else "run", sha256=raw["sha256"], length=raw["bytes"],
            segment_id=identifier), self.copy_done)
        if not started:
            self._transfer = None
            self.receipt.hide()
        return started

    def _copy_progress(self):
        path, total, robot_id, start, initial = self._transfer
        try:
            size = path.lstat().st_size
        except FileNotFoundError:
            return
        except OSError:
            self.receipt.setText("无法读取本机临时文件进度，等待最终校验回执")
            return
        if initial is None or size < initial:
            self._transfer = (path, total, robot_id, time.monotonic(), size)
            initial = size
        rate = (size-initial) / max(.1, time.monotonic()-start)
        eta = f" · 约剩 {int((total-size)/rate)} 秒" if rate and size < total else ""
        self.receipt.setText(f"{robot_id} · {size/1048576:.2f} / {total/1048576:.2f} MiB · "
                             f"{rate/1048576:.2f} MiB/s{eta} · 尚未校验")

    def copy_done(self, result):
        self._transfer = None
        item = result.get("copy") or {}
        if item.get("path"):
            self.receipt.setText("仅本机副本 · SHA256 已核对 · " + item["path"])
            self.receipt.show()

    def mark(self):
        if not self.marker_pending and self._robot():
            return self._request("mtbf_mark", self._payload(), self.show_view)
        return False

    def sync(self):
        if self._stopped:
            return False
        self._observe_source(self._robot())
        return self._run_request("mtbf_sync")

    def start(self, *, switch_from=None):
        if (self.view or {}).get("offline_task"):
            return self._task_op("switch" if switch_from else "resume")
        if self._robot() is None:
            self.status.setText("请先在设备连接中接入真实机器人，再开始运行段。")
            return False
        self._observe_source(self._robot())
        if self._identity.get("conflict"):
            self.status.setText(self._identity.get("reason") or "实机身份冲突，核对后再开始。")
            return False
        if self.mode.currentData() == "mtbf" and not self.selected_plan():
            self.status.setText("请手动选择 MTBF 计划样品或填写已有计划样品编号。")
            return False
        if self._automatic() and not self._identity.get("sn"):
            self.status.setText(self._identity.get("reason") or "请先同步核对实机 SN，旧设备可在更多设置填写 SN。")
            return False
        if len(self.selected_plan()) > 64:
            self.status.setText("计划编号最多 64 个字符，请从列表选择或核对手输编号。")
            return False
        return self._run_request("mtbf_start", sn=self.sn.text().strip(), action=self.action.currentData(),
                                 scene=self.scene.text().strip(), operator=self.operator.text().strip(),
                                 switch_from=switch_from)

    def _switch_action(self, _index):
        row = self._current()
        if row and row["action"] != self.action.currentData():
            if not self.start(switch_from=row["segment_id"]):
                self.action.setCurrentIndex(self.action.findData(row["action"]))

    def finish(self, reason, *, pause=False):
        if (self.view or {}).get("offline_task"):
            return self._task_op("pause" if pause else ("interrupt" if reason=="interrupted" else "take"))
        current = self._current()
        if current is None:
            self.status.setText("已连接的机器人没有正在记录的运行段；请先同步核对。")
            return False
        if not self._available or current is not self._current():
            self.status.setText("运行段状态已变化，请重新同步核对。")
            return False
        return self._run_request("mtbf_end", segment_id=current["segment_id"], reason=reason,
                                 sn=current.get("sn", ""), pause=pause)

    def _fill_plans(self, plans, local_codes=(), *, preselect=True, local_sn_labels=None):
        typed = self.selected_plan()
        self.plan.blockSignals(True)
        try:
            self.plan.clear()
            for item in plans:
                code = item["plan_code"]
                name = str(item.get("display_name") or code)[:200]
                if (item.get("test_plan") or {}).get("name"):
                    name = item["test_plan"]["name"] + " · " + name
                self.plan.addItem(name if name == code else f"{name}（{code}）", code)
            if typed.startswith("AUTO-SN-") and typed not in local_codes:
                self.plan.addItem("历史记录 · 按 SN 记录", typed)
            for code in local_codes:
                sn = (local_sn_labels or {}).get(code)
                self.plan.addItem(f"SN  {sn}" if sn else _plan_name(code), code)
            index = next((i for i in range(self.plan.count())
                          if typed in {self.plan.itemText(i), self.plan.itemData(i)}), -1)
            if index >= 0:
                self.plan.setCurrentIndex(index)
            elif typed or not plans or not preselect:
                self.plan.setCurrentIndex(-1)
                self.plan.setEditText(typed)
            else:
                self.plan.setCurrentIndex(0)
        finally:
            self.plan.blockSignals(False)

    def _show_summary(self, view):
        progress = view["progress"]
        summary = view.get("summary") or {}
        total_today = clock(sum((summary.get("today") or {}).values()))
        daily = self.mode.currentData() == "daily"
        line = f"今日 {total_today}  ·  累计 {clock(progress['hours_total'] * 3600)}"
        if not daily:
            line += f"  ·  问题 {summary.get('issues', 0)} 段  ·  需维修 {summary.get('repairs', 0)} 段"
        if progress.get("source_kind") == "simulated":
            line = "模拟数据 simulated · " + line
        self.summary.setText(line if view.get("plan_code") else "")

    def show_view(self, value, *, history_only=False):
        view = (value or {}).get("mtbf")
        if not view:
            return
        robot = self._robot()
        identity = view.get("identity")
        if identity is not None:
            if not robot or identity.get("robot_id") != robot["robot_id"]:
                return
            if not identity.get("sn") or (self._identity.get("sn") and self._identity["sn"] != identity["sn"]):
                self.plan.clearEditText()
                self.sn.clear()
            self._identity = identity
            if not history_only:
                self._next_sync = time.monotonic() + (60 if identity.get("sn") else 15)
        elif view.get("connected"):
            self._next_sync = time.monotonic() + 60
        selected = self._selection().get("segment_id")
        previous = self.view or {}
        if (previous.get("plan_code"), previous.get("robot_id")) != (view.get("plan_code"), view.get("robot_id")):
            if not view.get("current"):
                self.sn.clear()
            self.receipt.hide()
        self.view = view
        if view.get("connected") and not history_only:
            self._last_receipt = view.get("listing_at") or time.monotonic()
        incident = view.get("incident") or value.get("incident") or {}
        self._fill_history([incident, *view.get("incident_history", [])], view.get("incident_total", 0))
        self.pending.clear()
        for item in view.get("pending_by_robot", []):
            self.pending.addItem(f"{item['robot_id']} · {item['count']} 条", item["robot_id"])
        task=view.get("offline_task")
        self.official.setText(desktop_mtbf_flow.statistics_label(view))
        conflicts=(view.get("workflow") or {}).get("conflicts",[])
        self.conflict_button.setVisible(bool(conflicts and view.get("can_upload")))
        if conflicts and view.get("can_upload"):
            self.conflict_button.setText(f"处理冲突（{len(conflicts)}）")
            self._conflict_prompt.start(0)
        if task and view.get("connected"):
            self._set_mode("mtbf")
            self.plan.blockSignals(True)
            self.plan.setEditText(task["run"]["plan_code"])
            self.plan.blockSignals(False)
        if view.get("current") and view["current"].get("plan_code") and view.get("connected"):
            self._set_mode("daily" if view["current"]["plan_code"] == mtbf_result.DAILY else "mtbf")
            self.plan.blockSignals(True)
            self.plan.setEditText(view["current"]["plan_code"] if self.mode.currentData() == "mtbf" else "")
            self.plan.blockSignals(False)
        self._fill_plans(view.get("plans") or [], view.get("local_codes", ()), preselect=False,
                         local_sn_labels=view.get("local_sn_labels"))
        serial = self._identity.get("sn") or (view.get("plan") or {}).get("serial_number") or ""
        if serial or identity is not None:
            self.sn.setText(serial)
        self.sn.setReadOnly(bool(serial))
        self.sn.setToolTip("请核对实机铭牌。缺少 SN 的离线段仅能本地留存，不能自动归入已绑定样品。")
        progress = view["progress"]
        summary = view.get("summary") or {}
        today = summary.get("today") or {}
        total_today = clock(sum(today.values()))
        daily = self.mode.currentData() == "daily"
        self._show_summary(view)
        rows = [(item["label"], f"{item['hours']:.2f}",
                 "—" if item["plan_hours"] is None else f"{item['plan_hours']:g}",
                 "—" if item["completion"] is None else f"{item['completion'] * 100:.1f}%", clock(today.get(item["action"], 0)))
                for item in progress["actions"]]
        rows.append(("合计", f"{progress['hours_total']:.2f}", "—" if not progress['plan_hours'] else f"{progress['plan_hours']:g}",
                     "—" if progress["completion"] is None else f"{progress['completion'] * 100:.1f}%", total_today))
        _fill(self.progress, rows if view.get("plan_code") else [])
        self.segments.clearSelection()
        _fill(self.segments, [(
            _local_time(item["started_at"]) + (" · 历史" if item.get("in_test_plan") is False else ""),
            ACTIONS.get(item["action"], "待确认"), item.get("policy") or item.get("part",{}).get("policy") or item["scene"],
            clock(item["duration_seconds"]), self._state_text(item), item["fault_count"] or "")
            for item in view["segments"]])
        for i, row in enumerate(view["segments"]):
            if selected and row["segment_id"] == selected:
                self.segments.selectRow(i)
        self._selection_changed()
        count = view.get("plan_segment_count")
        segment_title = f"运行段 · {view.get('total', 0)}"
        if count is not None:
            segment_title += f" · 本期 {count}"
        self.segment_heading.setText(segment_title)
        progress_title = "动作累计" if progress.get("plan_hours") else "实测累计 · 未设置目标"
        test_plan = view.get("test_plan")
        tooltip = ""
        if test_plan:
            prefix = "参考方案" if test_plan.get("provisional") else "测试计划"
            if test_plan.get("cached"):
                prefix = "上次同步"
            if not test_plan.get("code"):
                prefix = "实测累计"
            target = f" · {test_plan['hours']:g} h" if test_plan.get("hours") else ""
            name = test_plan["name"]
            tooltip = f"{prefix} · {name}{target}"
            if test_plan.get("version"):
                tooltip += f" · 第 {test_plan['version']} 版"
                tooltip += "。按运行段开始时间归属，历史段不计入本期，未设目标的动作仍记录。"
            short = self.progress_heading.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 184)
            progress_title = f"{prefix} · {short}{target}"
        self.progress_heading.setToolTip(tooltip)
        self.progress_heading.setText(progress_title)
        current = view.get("current")
        if current and current.get("action")=="PENDING":
            self.action.setPlaceholderText("待确认")
            self.action.setCurrentIndex(-1)
        elif self.action.currentIndex()<0 and not task:
            self.action.setCurrentIndex(0)
        if current and current.get("state") == "running" and current.get("action") in ACTIONS:
            self.action.setCurrentIndex(self.action.findData(current["action"]))
        self._highlight_action()
        self._watching = bool(current and current.get("state") == "running")
        if self._watching:
            if self._follow_segment != current["segment_id"]:
                self.scene.setText(current.get("scene") or "")
            self._paused = None
            self._follow_segment = current["segment_id"]
            if not history_only:
                self._next_watch = time.monotonic() + 5
        if not self._identity and current and current.get("sn") and not serial and view.get("connected"):
            self.sn.setText(current["sn"])
        self._live = ((current["segment_id"], current["duration_seconds"], self._last_receipt)
                      if current and current["state"] == "running" and view.get("connected") else None)
        parts = []
        sync = view.get("last_sync") or {}
        for side, title in (("robot", "机器人"), ("platform", "平台")):
            state = (value.get(side) if isinstance(value.get(side), dict) else None) or sync.get(side) or {}
            if state.get("state") == "error":
                parts.append(f"{title}同步未完成：{state.get('message', '')}")
        if view.get("auto_pending"):
            parts.append(f"待自动上传 {view['auto_pending']} 条运行事件")
        elif view.get("online"):
            parts.append(f"本机未上传平台 {view['unsent']} 条")
        if view.get("online") and view.get("selected_sn") and not self._automatic():
            count = sum(p["count"] for p in view.get("pending_by_robot", ()))
            parts.append(f"所选 SN 待传 {count} 条")
        if view.get("pending_start"):
            parts.append("开始请求尚未确认，请先同步")
        if view.get("not_on_robot"):
            parts.append(f"待写回机器人 {view['not_on_robot']} 条")
        if not view.get("online"):
            parts.append("未登录研发平台 · 本地记录，登录后按权限同步")
        elif not view.get("can_upload"):
            parts.append("当前账号只读，运行事件未上传平台")
        if view.get("online") and not parts[0].startswith(("平台同步", "机器人同步")):
            parts.insert(0, "研发平台已登录")
        if daily:
            parts = [part for part in parts if part.startswith("机器人同步") or "请求" in part]
            parts.append("日常记录仅本机与机器人保存")
        if task:
            hint="已手动暂停" if task.get("paused") else "离线续记"
            parts.append(f"{hint} · {len(task['ids'])} 段 · 取出后结束任务")
        elif self._watching:
            parts.append("推理暂停自动结束记录" if view.get("pause_detection") else "先停止推理，再结束记录")
        self.status.setText(" · ".join(parts))
        self.warnings.setText("\n".join(view.get("warnings") or ()))
        self.warnings.setVisible(bool(view.get("warnings")))
        if value.get("retrieved"):
            self.receipt.setText(f"已取出并核验 {value['retrieved']} 段原件，已停止续记。策略已写回机器人。选择运行段登记故障。")
            self.receipt.show()
            self._follow_segment=None
            for i,row in enumerate(view["segments"]):
                if row["segment_id"]==value.get("last_piece"):
                    self.segments.selectRow(i)
                    break
        if not task and not history_only and not current and self._follow_segment:
            ended = value.get("followed") or next((s for s in view["segments"]
                                                   if s["segment_id"] == self._follow_segment), None)
            if ended and ended.get("ended_at") and ended["segment_id"] == self._follow_segment:
                self._follow_segment = None
                if (ended["segment_id"] != self._paused and not self._identity.get("conflict")
                        and ended["state"] in {"interrupted", "normal"}
                        and ended["robot_id"] == view.get("robot_id")
                        and (not self._identity.get("sn") or self._identity["sn"] == ended["sn"])):
                    self._report(ended)
            elif view.get("connected"):
                self._next_sync = time.monotonic() + 5
        self.tick()

    def _highlight_action(self):
        view = self.view or {}
        rows = (view.get("progress") or {}).get("actions", ())
        self.action_progress.hide()
        if not view.get("test_plan") or not self.progress.rowCount():
            return
        for index, row in enumerate(rows):
            selected = row["action"] == self.action.currentData()
            for column in range(self.progress.columnCount()):
                item = self.progress.item(index, column)
                item.setBackground(QColor("#e6f1ff") if selected else Qt.BrushStyle.NoBrush)
                item.setForeground(QColor("#134c9a" if selected else "#213955"))
                font = item.font()
                font.setBold(selected)
                item.setFont(font)
            if selected:
                target = row.get("plan_hours")
                hours = f"{row['hours']:.2f}" + (f" / {target:g}" if target else "")
                self.action_progress.setText(f"{row['label']}累计  {hours} h")
                self.action_progress.setToolTip(self.progress_heading.text())
                self.action_progress.show()

    def _show_metrics(self, latest, selected):
        text = ("所选运行段 · " if selected else "最新运行段 · ") + key_text(latest and latest["key"])
        if latest and latest.get("faults"):
            fault = latest["faults"][-1]
            text += f"\n最近事件：{fault['source']}：{fault['message']}"
        segment = (latest or {}).get("segment_id") or ""
        points = ((self.view or {}).get("checkpoint_series") or {}).get(segment)
        self.chart.reset(points)
        self.chart.setVisible(bool(points))
        self.trend_mode.setEnabled(bool(points))
        self.chart_caption.setText(f"本段全部趋势点（时:分） · 共 {len(points)} 点"
                                   if points else "暂无可用检查点。同步后选择运行段查看。")
        self.trend_heading.setText(("所选运行段" if selected else "最新运行段") + "趋势" +
                                   ("  ·  " + segment[:8] if segment else ""))
        self.trend_heading.setToolTip(segment)
        self.key.setText(text)
        self.key.setVisible(bool(latest and latest.get("faults")))
        values = (latest or {}).get("key") or {}
        ratio = values.get("missing_ratio")
        measurements = (_number(values.get("motor_temperature_max"), " ℃"),
                        _number(values.get("mos_temperature_max"), " ℃"),
                        _number(values.get("battery_soc_min"), "%"),
                        _number(values.get("battery_voltage_min"), " V", 2),
                        str(values.get("exception_count", "—")),
                        _number(ratio * 100 if ratio is not None else None, "%", 2),
                        str(values.get("observations", "—")))
        for metric, reading in zip(self.readings, measurements):
            metric.setText(reading)
            metric.setToolTip(text)
        if latest and latest.get("faults"):
            self.key.setText(text.split("\n")[-1])

    def _observe_source(self, robot):
        if self._source == robot:
            return
        changed = self._source and robot and self._source != robot
        self._source = dict(robot) if robot else None
        self._source_generation += 1
        self._next_sync = time.monotonic() + 0.5
        # Drop a former discovery immediately. Manual history remains browsable offline.
        different_robot = robot and self.view and self.view.get("robot_id") != robot["robot_id"]
        reconnect = robot and self.view and self.view.get("identity") and not self._identity
        if changed or different_robot:
            for dialog in self.findChildren(QDialog):
                dialog.reject()
            self._follow_segment = None
            if self.result_dialog:
                self.result_dialog.reject()
        if self._identity or changed or different_robot or reconnect:
            self._paused = None
            self.summary.clear()
            if changed or (self.view or {}).get("robot_id"):
                self._set_mode("daily")
            if changed or different_robot or reconnect:
                self._watching = False
                self.view = None
                self._fill_history([], 0)
                self._show_metrics(None, False)
                self.segment_heading.setText("运行段 · 0")
                self.progress_heading.setText("动作累计")
                self.progress_heading.setToolTip("")
                self.action_progress.hide()
                self.segments.setRowCount(0)
                self.progress.setRowCount(0)
                self.receipt.hide()
                self.warnings.hide()
                self.current.setToolTip("")
            self._identity = {}
            self._live = None
            self.plan.blockSignals(True)
            self.plan.clear()
            self.plan.blockSignals(False)
            self.plan.clearEditText()
            self.sn.clear()
            self.scene.clear()
            self.operator.clear()
            self.sn.setReadOnly(False)
            self.status.setText("正在读取实机登记与运行记录…" if robot else "已断开 · 保留本机记录")

    def tick(self):
        if self._stopped:
            return
        if self._transfer:
            self._copy_progress()
        robot = self._robot()
        self._observe_source(robot)
        view = self.view or {}
        current = view.get("current")
        if robot is None:
            text = "未连接真实机器人：已开始的运行段继续在机器人上记录，重连后自动核对。"
            if current and current.get("state") in {"running", "lost"}:
                text += "当前时长为最后一次同步值。"
        elif self._identity and (self._automatic() or current and not self._current()):
            serial = self._identity.get("sn")
            label = self._identity.get("plan_label") or _plan_name(self.selected_plan())
            if self._identity.get("conflict") or not serial:
                text = self._identity.get("reason") or "实机 SN 未登记，请核对设备"
                if current and not self._identity.get("conflict") and not current.get("plan_code", "").startswith("AUTO-SN-"):
                    text += " · 旧运行段请在更多设置核对样品和 SN 再同步"
            else:
                code = self._identity.get("matched_code")
                if code and label.startswith(code):
                    label = "所选计划" + label[len(code):]
                text = f"SN  {serial}   ·   {label}"
        elif self._automatic():
            text = f"已连接 {robot['robot_id']} · 正在自动核对 SN"
        else:
            serial = current.get("sn") if current else (view.get("plan") or {}).get("serial_number")
            text = f"已连接   {robot['robot_id']}     /     SN   {serial or '未绑定'}"
        self.connection.setText(text)
        if current:
            seconds = current["duration_seconds"]
            if self._live and robot and self._live[0] == current["segment_id"] and view.get("robot_id") == robot["robot_id"]:
                if time.monotonic() - self._last_receipt <= 90:
                    seconds = self._live[1] + time.monotonic() - self._live[2]
                else:
                    self.connection.setText(text + "   ·   显示上次同步值")
            label = ACTIONS.get(current.get("action"), "策略待确认")
            state = current["state_label"]
            if state == "运行中" and (not self._live or not robot or time.monotonic() - self._last_receipt > 90
                                   or view.get("robot_id") != robot["robot_id"]):
                state = "上次记录 · 待同步"
            self.current.setToolTip(f"{current.get('robot_id', '')} · SN {current.get('sn') or '未登记'} · {current['segment_id']}")
            scene = f" · {current['scene']}" if current.get("scene") else ""
            self.current.setText(f"SN  {current.get('sn') or '未登记'}     /     {label}{scene} · "
                                 f"已运行 {clock(seconds)} · {state}")
        else:
            task=view.get("offline_task")
            if task:
                self.current.setText("人工暂停 · 点击继续记录" if task["paused"] else "任务保留 · 等待推理恢复或取出上一段记录")
            else:
                self.current.setText("记录已暂停 · 暂停期间不计时" if self._paused else "当前没有运行段")
        self._update_buttons()
        editing = self.options.isVisible() and any(widget.hasFocus() for widget in
                   (self.plan, self.plan.lineEdit(), self.scene, self.operator, self.sn))
        if robot and self._available and not self._confirming and not self.result_dialog and not editing:
            if time.monotonic() >= self._next_sync and (self._watching or self._automatic() and self.isVisible()):
                self.sync()
            elif (self._watching and self._follow_segment and view.get("pause_detection")
                  and time.monotonic() >= self._next_watch):
                self._run_request("mtbf_sync", watch=True)

    def _update_buttons(self):
        connected = self._robot() is not None
        running = self._current() is not None
        view = self.view or {}
        robot_id = (self._robot() or {}).get("robot_id")
        active = (view.get("current") or {}).get("state") == "running" and view.get("robot_id") == robot_id
        conflict = bool(self._identity.get("conflict"))
        daily = self.mode.currentData() == "daily"
        missing = not daily and (not self.selected_plan() or self.selected_plan().startswith("AUTO-SN-"))
        self.start_button.setText("继续记录" if self._paused else "开始记录")
        task=view.get("offline_task")
        if task:
            self.start_button.setText("继续记录" if task["paused"] else "等待推理")
        self.end_button.setText("取出上一段记录" if task else "结束记录")
        self.end_button.setToolTip("核验所有分段后停止续记，不停止策略" if task else "请先在机器人端停止推理，再结束记录")

        self.mode.setEnabled(self._available and not active and not task)
        self.flow_bar.setVisible(not daily)
        row=self._selection()
        allow=bool(self._available and row.get("end_event") and row.get("sn")==view.get("selected_sn"))
        awaiting=bool(row and row["segment_id"] in (task or {}).get("ids",()))
        allow=allow and not awaiting
        self.assign_button.setEnabled(allow)
        self.repair_button.setEnabled(allow and row.get("workflow_state")=="待维修")
        self.retest_button.setEnabled(allow and row.get("workflow_state")=="待复测")
        self.pause_button.setEnabled(self._available and running)
        self.report_button.setVisible(not daily)
        self.report_button.setEnabled(self._available and not awaiting and mtbf_result.can_report(self._selection()))
        self.start_button.setEnabled(self._available and connected and not active and not conflict and not missing and (not task or task["paused"]))
        self.details_button.setEnabled(self._available and bool(self._selection()))
        self.previous_page.setEnabled(self._available and view.get("offset", 0) > 0)
        self.next_page.setEnabled(self._available and view.get("offset", 0) + 20 < view.get("total", 0))
        self.previous_page.setVisible(view.get("total", 0) > 20)
        self.next_page.setVisible(view.get("total", 0) > 20)
        detached = bool(self._online() and not connected and view.get("can_upload")
                        and self.pending.count() and (view.get("plan") or {}).get("serial_number")
                        and (view.get("plan") or {}).get("editable") is True)
        self.pending.setVisible(detached)
        self.resend.setVisible(detached)
        self.resend.setEnabled(self._available and view.get("plan_code") == self.selected_plan())
        self.clear_intent.setVisible(bool(connected and view.get("pending_start") and view.get("robot_id") == robot_id))
        self.clear_intent.setEnabled(self._available)
        self.mark_receipt.setVisible(bool(self._marker_robot and self._marker_robot == robot_id))
        can_take=bool(task and connected and view.get("connected") and not conflict and robot_id==view.get("robot_id")
                      and self._identity.get("sn")==task["run"]["sn"])
        self.end_button.setEnabled(self._available and (running or can_take))
        self.interrupt_button.setEnabled(self._available and running)
        self.sync_button.setEnabled(self._available)
        robot = self._robot() or {}
        selected = self._selection()
        self.save_run.setEnabled(bool(self._available and selected.get("raw")
                                  and selected.get("robot_id") == robot.get("robot_id")))
        self.save_incident.setEnabled(self._available and connected)
        self.history.setEnabled(self._available)
        self.history_prev.setVisible(bool(self._history_offset or self._history_total > 50))
        self.history_next.setVisible(bool(self._history_offset or self._history_total > 50))
        self.history_prev.setEnabled(self._available and connected and self._history_offset > 0)
        self.history_next.setEnabled(self._available and connected and self._history_offset+50 < self._history_total)
        self.mark_button.setEnabled(connected and not self.marker_pending)
        self.mark_button.setText("标记中…" if self.marker_pending else "标记摔倒")
        editable = self._available and not active and not conflict and not task
        self.plan.setEnabled(editable and not daily)
        self.sn.setEnabled(self._available and not conflict and not self._identity.get("sn") and not running)
        self.action.setEnabled(editable or self._available and running)
        for widget in (self.scene, self.operator):
            widget.setEnabled(editable)
