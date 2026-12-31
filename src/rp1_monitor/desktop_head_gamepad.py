"""Live and saved views of a single SYS-016 controller test."""
import threading
from collections import deque

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
)

from . import head_gamepad as pad
from .desktop_factory import _table
from .desktop_factory_workbench import _label


def _panel(keys, cells, names=pad.NAMES):
    table = _table(["操作", "NX 输入", "RK3588 /joy", "结果"])
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    table.setWordWrap(False)
    table.setStyleSheet("""
        QTableWidget {background: white; color: black; gridline-color: black;
                      border: 1px solid black; font-size: 14px;}
        QTableWidget::item {padding: 0 4px; color: black; background: white;}
        QHeaderView::section {padding: 4px; background: white; color: black;
            border: 0; border-right: 1px solid black; border-bottom: 1px solid black;
            font-size: 14px; font-weight: bold;}
    """)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().hide()
    table.verticalHeader().setMinimumSectionSize(24)
    table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setRowCount(len(keys))
    for n, key in enumerate(keys):
        cells[key] = []
        for i, text in enumerate((names[key], "—", "—", "未测试")):
            item = QTableWidgetItem(text)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(n, i, item)
            cells[key].append(item)
    return table


def _inputs(values):
    return "、".join(pad.NAMES[k] + (f" {v:+.2f}" if k in pad.AXES else "") for k, v in values.items())


class GamepadDialog(QDialog):
    def __init__(self, parent, sn, robot, *, quick=True, saved=None):
        super().__init__(parent)
        self.cancel, self.stop = threading.Event(), threading.Event()
        self.updates = deque(maxlen=1)
        self.running = not saved
        self.quick = pad.is_quick(saved["gamepad"]) if saved else quick
        mode = "手柄穿透快检" if self.quick else "完整手柄映射（27 项）"
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setWindowTitle(f"SYS-016 · {mode} · {robot} · {sn}")
        screen = self.screen().availableGeometry()
        width, height = (830, 450) if self.quick else (1240, 792)
        self.resize(min(width, screen.width() - 35), min(height, screen.height() - 65))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(9)
        title = QHBoxLayout()
        heading = _label(mode, "workbenchSection")
        heading.setWordWrap(False)
        heading.setStyleSheet("font-size:19px;font-weight:700;")
        title.addWidget(heading, 1)
        self.score = _label("正在核对主控和 NX 版本…", "workbenchSection")
        self.score.setStyleSheet("font-size:16px;font-weight:600;")
        self.score.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        title.addWidget(self.score, 2)
        layout.addLayout(title)
        self.help = _label("接收器插在 NX。先退出推理和运控，断开电机动力并固定机身。松开手柄，回中 0.5 秒。")
        layout.addWidget(self.help)
        flow = QHBoxLayout()
        self.sources = {}
        for side, name in (("nx", "NX 输入"), ("rk", "RK3588 /joy")):
            field = _label(name + "　等待连接")
            field.setStyleSheet("background:white;color:#173255;padding:8px 12px;border-radius:6px;font-weight:600;")
            flow.addWidget(field, 1)
            self.sources[side] = field
        layout.addLayout(flow)
        self.hint = _label("正在启动只读监听，请保持手柄回中。")
        self.hint.setStyleSheet("color:#174dba;font-weight:600;")
        layout.addWidget(self.hint)
        tables = QHBoxLayout()
        self.cells = {}
        if self.quick:
            names = {"a": "A 键", "stick": "左摇杆", "release": "松开复位"}
            tables.addWidget(_panel(names, self.cells, names))
        else:
            left = _panel([k for k in pad.NAMES if k in pad.BUTTONS and k not in ("ltb", "rtb")], self.cells)
            right = _panel([*pad.AXES, "ltb", "rtb"], self.cells)
            tables.addWidget(left, 1)
            analog = QVBoxLayout()
            analog.addWidget(right, 1)
            analog.addWidget(_label("摇杆逐向推到底再回中。扳机慢慢扣到一半，稍停后扣到底再松开。"
                                    "LT / RT 数字键随扳机一起测。", "workbenchHelp"))
            tables.addLayout(analog, 1)
        layout.addLayout(tables, 1)
        bottom = QHBoxLayout()
        self.note = _label("按 A 松开 → 推左摇杆再松开。两次都有结果后自动保存。" if self.quick else
                           "每次只动一个控件，保持约 1 秒再松开。全部通过后自动保存。", "workbenchHelp")
        bottom.addWidget(self.note, 1)
        self.exit_button = QPushButton("取消本次")
        self.exit_button.setObjectName("workbenchQuiet")
        self.exit_button.setStyleSheet("background:white;color:#21395a;border:1px solid #abbeda;")
        self.exit_button.setAutoDefault(False)
        self.exit_button.clicked.connect(self.reject)
        bottom.addWidget(self.exit_button)
        self.save_button = QPushButton("结束并保存")
        self.save_button.setAutoDefault(False)
        self.save_button.setObjectName("workbenchPrimary")
        self.save_button.clicked.connect(self._stop)
        self.save_button.setEnabled(False)
        bottom.addWidget(self.save_button)
        layout.addLayout(bottom)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        if saved:
            self.complete(saved["gamepad"], "本轮已保存记录 · " + saved["at"])
        else:
            self.timer.start(80)

    def _stop(self):
        self.stop.set()
        self.save_button.setEnabled(False)
        self.note.setText("正在停止监听并核对主控身份…")

    def reject(self):
        if self.running:
            self.cancel.set()
            self.timer.stop()
        super().reject()

    def _paint_rows(self, data):
        for key, (name, field, nx, rk, text) in zip(self.cells, pad.lines(data)):
            action = pad.quick_actions(data)[1] if key == "stick" else key
            row = data["rows"].get(action)
            tip = f"{name} · {field}\nNX {nx}　RK3588 {rk}　{text}"
            if row and action in pad.TRIGGERS:
                tip += "\n半扣对照" + ("已匹配" if row["mid"] else "未匹配")
            for item, value in zip(self.cells[key], (name, nx, rk, text)):
                if item.text() != value:
                    item.setText(value)
                if item.toolTip() != tip:
                    item.setToolTip(tip)
            result = self.cells[key][-1]
            bold = bool(row) and pad.status(action, row) != "pass"
            if result.font().bold() != bold:
                font = result.font()
                font.setBold(bold)
                result.setFont(font)

    def poll(self):
        if not self.updates:
            return
        update = self.updates.pop()
        data = update["data"]
        self._paint_rows(data)
        self.score.setText(pad.progress_text(data) + f"　剩余 {update['seconds']} 秒")
        for side, label in self.sources.items():
            name = "NX 输入" if side == "nx" else "RK3588 /joy"
            current = _inputs(update["held"][side]) or ("已松开" if side in update["centered"] else "未回中")
            info = update["status"][side] or f"近 1 秒 {update['hz'][side]} 帧　{current}"
            label.setText(name + "　" + info)
        self.save_button.setEnabled(not self.stop.is_set() and data["frames"]["nx"] > 0)
        if self.quick:
            text = self._quick_hint(update)
        elif update["focus"]:
            key = update["focus"][0]
            row = data["rows"][key]
            if key in pad.TRIGGERS and not row["mid"] and row["paired"]:
                text = pad.NAMES[key] + "　没能核对半扣，请松开后再慢扣一次。"
            elif key in pad.TRIGGERS and not row["mid"]:
                text = pad.NAMES[key] + "　请慢慢扣到一半，保持片刻。"
            elif key in pad.TRIGGERS and not row["paired"]:
                text = pad.NAMES[key] + "　两端半扣一致，请继续扣到底。"
            else:
                text = "正在核对 " + "、".join(pad.NAMES[k] for k in update["focus"]) + "，请松开并等待两端复位。"
        elif not update["ready"]:
            text = "等待两端连续收到中位数据。请松开全部按键和扳机，让摇杆回中。"
        else:
            last = update["last"]
            text = (pad.NAMES[last] + " " + pad.explanation(last, data["rows"][last]) + "　") if last else ""
            todo = [k for k in pad.required(data["optional"]) if pad.status(k, data["rows"].get(k)) != "pass"]
            text += ("下一项建议测 " + pad.NAMES[todo[0]] + "，也可按任意顺序复测。" if todo else "全部已穿透，正在保存。")
        self.hint.setText(text)

    @staticmethod
    def _quick_hint(update):
        data = update["data"]
        if data["end"] == "complete":
            return "两次操作均已穿透并复位，正在保存。"
        if data["end"] == "failed":
            return "快检不通过，正在保存本次结果。"
        if update["focus"]:
            key = update["focus"][0]
            if data["rows"][key]["paired"]:
                return "两端均已收到，请松开 A 键。" if key == "a" else "两端方向一致，请松开左摇杆。"
            return "等待主控收到 A 键，请稍停。" if key == "a" else "请将左摇杆推到底，稍停再松开。"
        if not update["ready"]:
            return "请松开手柄，等待 NX 和 RK3588 两端数据就绪。"
        todo = [k for k in pad.quick_actions(data) if pad.status(k, data["rows"].get(k)) == "incomplete"]
        if not todo:
            return "正在核对两端复位。"
        key = todo[0]
        reason = pad.explanation(key, data["rows"][key]) + "。请重试。 " if key in data["rows"] else ""
        return reason + ("请按下 A 键，稍停再松开。" if key == "a" else "请向任意方向推左摇杆，稍停再松开回中。")

    def complete(self, data, message):
        self.timer.stop()
        self.running = False
        self.exit_button.setText("关闭")
        self.save_button.hide()
        self.note.setText(message)
        self.help.setText("快检只核对 A 键和左摇杆的一次操作及复位。其他控件可在「高级选项」中逐项检查。" if self.quick
                          else "每行显示同一次动作两端的峰值和复位状态。将鼠标移到行上可查看 /joy 下标和扳机半扣结果。")
        if data is None:
            self.hint.setText("本次未保存")
            self.score.setText("监听已结束")
            return
        self._paint_rows(data)
        self.score.setText(pad.progress_text(data))
        for side, label in self.sources.items():
            name = "NX 输入" if side == "nx" else "RK3588 /joy"
            count = data["frames"][side]
            result = ("已识别手柄" if side == "nx" else "已收到数据") if count else "未收到数据"
            label.setText(f"{name}　{result} · {count} 帧")
        self.hint.setText(pad.ENDINGS[data["end"]] + "　" + {
            "pass": "快检通过，A 键和左摇杆已穿透并复位。" if self.quick else "全部适用按键、方向和扳机已穿透并复位。",
            "fail": "有未穿透或映射异常的操作，请查看明细。",
            "incomplete": "证据未齐，未测项没有使用历史结果。"}[pad.verdict(data)])
