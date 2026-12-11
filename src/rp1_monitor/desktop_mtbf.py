"""MTBF 运行 panel: start or end the connected robot's run segments and follow each sample's hours.

Run records are unverified operating time. Ending a segment ends its recording only; the robot keeps
running its policy. Every network step goes through the platform window's ``request`` (a background
job), and the panel works without a platform login (robot and this desktop only).
"""

import time
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .mtbf_events import ACTIONS

NOTICE = ("运行记录（未核实），不计入正式 MTBF；正式结果须归档核实并审批。"
          "结束运行段只结束记录，不会停止机器人策略或电机。")


def _label(value="", name="cardHint"):
    widget = QLabel(str(value))
    widget.setObjectName(name)
    widget.setWordWrap(True)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def clock(seconds):
    seconds = int(max(0, seconds or 0))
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
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(True)
    return table


def _fill(table, rows):
    table.setRowCount(len(rows))
    for index, row in enumerate(rows):
        for column, value in enumerate(row):
            table.setItem(index, column, QTableWidgetItem(str(value)))


class MtbfPanel(QWidget):
    """``request(action, payload, callback)`` runs in the background and returns False when busy.

    ``robot()`` gives the connected real robot's station context or None; ``online()`` tells
    whether a research session is valid (otherwise only the robot and this desktop are synced).
    """

    def __init__(self, request, robot, online, parent=None):
        super().__init__(parent)
        self._request, self._robot, self._online = request, robot, online
        self._available = True
        self._live = None
        self.view = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_label(NOTICE))
        form = QHBoxLayout()
        self.plan = QComboBox()
        self.plan.setEditable(True)
        self.plan.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.plan.setAccessibleName("MTBF计划样品")
        self.plan.lineEdit().setMaxLength(64)
        self.plan.lineEdit().setPlaceholderText("计划样品编号（未登录时可手动填写）")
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
        self.operator = QLineEdit()
        self.operator.setAccessibleName("MTBF执行人")
        self.operator.setMaxLength(64)
        self.operator.setPlaceholderText("执行人（默认当前账号）")
        form.addWidget(self.plan, 2)
        form.addWidget(self.action)
        form.addWidget(self.scene, 3)
        form.addWidget(self.operator, 1)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("开始运行段")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self.start)
        self.end_button = QPushButton("正常结束")
        self.end_button.clicked.connect(lambda: self.finish("normal"))
        self.interrupt_button = QPushButton("人工中断")
        self.interrupt_button.clicked.connect(lambda: self.finish("interrupted"))
        self.sync_button = QPushButton("同步")
        self.sync_button.clicked.connect(self.sync)
        for widget in (self.start_button, self.end_button, self.interrupt_button, self.sync_button):
            buttons.addWidget(widget)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.connection = _label()
        self.connection.setAccessibleName("MTBF机器人连接")
        layout.addWidget(self.connection)
        self.current = _label("当前没有运行段", "cardTitle")
        self.current.setAccessibleName("MTBF当前运行段")
        layout.addWidget(self.current)
        self.status = _label("尚未同步")
        layout.addWidget(self.status)
        self.warnings = _label()
        self.warnings.setAccessibleName("MTBF提示")
        self.warnings.setStyleSheet("color:#a52625")
        self.warnings.hide()
        layout.addWidget(self.warnings)
        self.progress = _table(("动作", "累计（小时）", "计划（小时）", "完成率"), "MTBF各动作累计与计划")
        layout.addWidget(self.progress, 1)
        self.key = _label(key_text(None))
        self.key.setAccessibleName("MTBF最新关键数据")
        layout.addWidget(self.key)
        self.segments = _table(("开始", "动作", "场景", "时长", "状态", "故障"), "MTBF近期运行段")
        layout.addWidget(self.segments, 1)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.tick()

    def set_available(self, enabled):
        self._available = bool(enabled)
        self._update_buttons()

    def selected_plan(self):
        value = self.plan.currentText().strip()
        index = self.plan.findText(value)
        return (self.plan.itemData(index) or value) if index >= 0 else value

    def _payload(self, **extra):
        return {"robot": self._robot(), "plan_code": self.selected_plan(), **extra}

    def _current(self):
        current = (self.view or {}).get("current")
        robot = self._robot()
        if (not current or current.get("state") != "running" or not robot
                or (self.view or {}).get("robot_id") != robot["robot_id"]):
            return None
        return current

    def refresh(self):
        """This desktop's records only; no robot or platform request."""
        return self._request("mtbf_view", self._payload(), self.show_view)

    def _plan_typed(self):
        if self.selected_plan() != ((self.view or {}).get("plan_code") or "") and self._available:
            self.refresh()

    def sync(self):
        return self._request("mtbf_sync", self._payload(), self.show_view)

    def start(self):
        if self._robot() is None:
            self.status.setText("请先在设备连接中接入真实机器人，再开始运行段。")
            return False
        if not self.selected_plan():
            self.status.setText("请选择或填写计划样品编号。")
            return False
        return self._request("mtbf_start", self._payload(
            action=self.action.currentData(), scene=self.scene.text().strip(),
            operator=self.operator.text().strip()), self.show_view)

    def finish(self, reason):
        current = self._current()
        if current is None:
            self.status.setText("已连接的机器人没有正在记录的运行段；请先同步核对。")
            return False
        return self._request("mtbf_end", self._payload(segment_id=current["segment_id"], reason=reason),
                             self.show_view)

    def _fill_plans(self, plans):
        typed = self.plan.currentText().strip()
        self.plan.blockSignals(True)
        try:
            self.plan.clear()
            for item in plans:
                code = item["plan_code"]
                name = item.get("display_name") or code
                self.plan.addItem(name if name == code else f"{name}（{code}）", code)
            index = next((i for i in range(self.plan.count())
                          if typed in {self.plan.itemText(i), self.plan.itemData(i)}), -1)
            if index >= 0:
                self.plan.setCurrentIndex(index)
            elif typed or not plans:
                self.plan.setCurrentIndex(-1)
                self.plan.setEditText(typed)
            else:
                self.plan.setCurrentIndex(0)
        finally:
            self.plan.blockSignals(False)

    def show_view(self, value):
        view = (value or {}).get("mtbf")
        if not view:
            return
        self.view = view
        self._fill_plans(view.get("plans") or [])
        progress = view["progress"]
        rows = [(item["label"], f"{item['hours']:.2f}",
                 "—" if item["plan_hours"] is None else f"{item['plan_hours']:g}",
                 "—" if item["completion"] is None else f"{item['completion'] * 100:.1f}%")
                for item in progress["actions"]]
        rows.append(("合计", f"{progress['hours_total']:.2f}", f"{progress['plan_hours']:g}",
                     "—" if progress["completion"] is None else f"{progress['completion'] * 100:.1f}%"))
        _fill(self.progress, rows if view.get("plan_code") else [])
        _fill(self.segments, [(
            _local_time(item["started_at"]), ACTIONS.get(item["action"], item["action"]), item["scene"],
            clock(item["duration_seconds"]), item["state_label"], item["fault_count"] or "")
            for item in view["segments"]])
        latest = view.get("latest")
        text = "最新运行段关键数据：" + key_text(latest and latest["key"])
        if latest and latest.get("faults"):
            fault = latest["faults"][-1]
            text += f"\n最近故障：{fault['source']}：{fault['message']}"
        self.key.setText(text)
        current = view.get("current")
        self._live = ((current["segment_id"], current["duration_seconds"], time.monotonic())
                      if current and current["state"] == "running" and view.get("connected") else None)
        parts = []
        sync = view.get("last_sync") or {}
        for side, title in (("robot", "机器人"), ("platform", "平台")):
            state = (value.get(side) if isinstance(value.get(side), dict) else None) or sync.get(side) or {}
            if state.get("state") == "error":
                parts.append(f"{title}同步未完成：{state.get('message', '')}")
        parts.append(f"本机未上传平台 {view['unsent']} 条")
        if view.get("not_on_robot"):
            parts.append(f"待写回机器人 {view['not_on_robot']} 条")
        if not view.get("online"):
            parts.append("未登录研发平台：只同步机器人和本机，登录后同步时上传平台")
        elif not view.get("can_upload"):
            parts.append("当前账号只读，运行事件未上传平台")
        self.status.setText(" · ".join(parts))
        self.warnings.setText("\n".join(view.get("warnings") or ()))
        self.warnings.setVisible(bool(view.get("warnings")))
        self.tick()

    def tick(self):
        robot = self._robot()
        view = self.view or {}
        current = view.get("current")
        if robot is None:
            text = "未连接真实机器人：已开始的运行段继续在机器人上记录；重新连接后点“同步”核对。"
            if current and current.get("state") in {"running", "lost"}:
                text += "当前时长为最后一次同步值。"
        elif view and view.get("robot_id") != robot["robot_id"]:
            text = f"已连接机器人 {robot['robot_id']}；请点“同步”读取它的运行段。"
        else:
            text = f"已连接机器人 {robot['robot_id']}。"
        self.connection.setText(text)
        if current:
            seconds = current["duration_seconds"]
            if self._live and robot and self._live[0] == current["segment_id"] and view.get("robot_id") == robot["robot_id"]:
                seconds = self._live[1] + time.monotonic() - self._live[2]
            label = ACTIONS.get(current.get("action"), current.get("action") or "")
            self.current.setText(f"当前运行段：{label} · {current.get('scene') or '未填写场景'} · "
                                 f"已运行 {clock(seconds)} · {current['state_label']}")
        else:
            self.current.setText("当前没有运行段")
        self._update_buttons()

    def _update_buttons(self):
        connected = self._robot() is not None
        running = self._current() is not None
        self.start_button.setEnabled(self._available and connected and not running)
        self.end_button.setEnabled(self._available and running)
        self.interrupt_button.setEnabled(self._available and running)
        self.sync_button.setEnabled(self._available)
        self.plan.setEnabled(self._available)
        for widget in (self.action, self.scene, self.operator):
            widget.setEnabled(self._available and not running)