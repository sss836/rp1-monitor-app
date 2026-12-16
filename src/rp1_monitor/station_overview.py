"""Workstation overview. Display only; never write to the acquisition source."""
from math import isfinite

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .models import metric_max_age_ms


def simple(value, digits=1):
    return "—" if value is None or not isfinite(value) else f"{value:.{digits}f}"


def metrics(payload, index, metric):
    key = f"joint.{index}.{metric}"
    value = payload.get("values", {}).get(key)
    age = payload.get("ages_ms", {}).get(key)
    if (not isinstance(value, (int, float)) or not isfinite(value) or
            not isinstance(age, (int, float)) or not 0 <= age <= metric_max_age_ms(key)):
        return "—"
    return simple(value, 3)


class JointOverview(QWidget):
    clicked_joint = Signal(int)

    def __init__(self):
        super().__init__()
        self.tiles = {}
        self.layout_grid = QGridLayout(self)
        self.layout_grid.setSpacing(7)
        self.layout_grid.setContentsMargins(0, 0, 0, 0)
        self.empty = QLabel("等待关节温度反馈")
        self.empty.setObjectName("trendEmpty")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.layout_grid.addWidget(self.empty, 0, 0)
        self.setMinimumHeight(160)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._columns = 0

    def update_values(self, rows):
        ids = tuple(row[0] for row in rows)
        columns = 7 if 25 <= len(ids) <= 28 else 6 if self.width() >= 500 else 5
        if self.width() < 450 and len(ids) > 0:
            columns = 4
        if tuple(self.tiles) != ids or columns != self._columns:
            self.empty.setVisible(not ids)
            self._columns = columns
            for tile in self.tiles.values():
                self.layout_grid.removeWidget(tile)
                tile.hide()
                tile.deleteLater()
            self.tiles.clear()
            for n, idx in enumerate(ids):
                tile = QPushButton()
                tile.setMinimumSize(61, 35)
                tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
                tile.setObjectName("jointTile")
                tile.clicked.connect(lambda _, j=idx: self.clicked_joint.emit(j))
                self.layout_grid.addWidget(tile, n // columns, n % columns)
                self.tiles[idx] = tile
        for idx, motor, view in rows:
            temp = motor.get("temperature")
            tile = self.tiles[idx]
            text = f"J{idx:02}  {simple(temp)}"
            if tile.text() != text:
                tile.setText(text)
            title = view["label"] + " · " + view["detail"]
            if motor.get("fault_code"):
                title += " · 原始故障码 " + str(motor["fault_code"])
            if tile.toolTip() != title:
                tile.setToolTip(title)
                tile.setAccessibleDescription(title)
            state = "fault" if motor.get("fault_code") or view["state"] == "hot" else (
                "missing" if temp is None else "data")
            if tile.property("state") != state:
                tile.setProperty("state", state)
                tile.style().unpolish(tile)
                tile.style().polish(tile)
                tile.update()


class Feedback(QFrame):
    clicked_joint = Signal(int)

    def __init__(self):
        super().__init__()
        self.setObjectName("healthCard")
        self._rows = []
        self._ids = []
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 6, 14, 9)
        root.setSpacing(4)
        bar = QHBoxLayout()
        title = QLabel("关节反馈")
        title.setObjectName("sectionTitle")
        bar.addWidget(title)
        self.summary = QLabel()
        self.summary.setObjectName("cardCaption")
        bar.addWidget(self.summary, 1)
        self.only = QPushButton("仅故障")
        self.only.setObjectName("secondary")
        self.only.setCheckable(True)
        self.only.toggled.connect(self.paint_rows)
        bar.addWidget(self.only)
        self.details = QPushButton("全部关节 →")
        self.details.setObjectName("textLink")
        bar.addWidget(self.details)
        root.addLayout(bar)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(["关节", "反馈状态", "故障码", "电机 °C", "MOS °C",
                                               "目标 rad", "反馈 rad", "速度 rad/s", "effort 单位待核"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(33)
        self.table.horizontalHeader().setMinimumSectionSize(85)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(130)
        self.table.setToolTip("双击关节或按 Enter 查看温度曲线")
        self.table.cellActivated.connect(self.open_joint)
        root.addWidget(self.table)

    def open_joint(self, row, column):
        if 0 <= row < len(self._ids):
            self.clicked_joint.emit(self._ids[row])

    def update_values(self, rows, payload):
        self._rows = []
        for idx, motor, view in rows:
            fault = motor.get("fault_code")
            temperature = motor.get("temperature")
            hot = view["state"] == "hot"
            state = ("故障上报" if fault else "超温" if hot else "缺数据" if
                     fault is None or temperature is None else "有反馈")
            values = [f"J{idx:02}", state, "—" if fault is None else f"{fault:g}",
                      simple(temperature), simple(motor.get("mos_temperature"))]
            values += [metrics(payload, idx, metric) for metric in ("policy_target", "position", "velocity", "torque")]
            self._rows.append((idx, bool(fault) or hot, tuple(values), view["detail"]))
        self.paint_rows()

    def paint_rows(self):
        shown = [row for row in self._rows if row[1] or not self.only.isChecked()]
        issues = sum(1 for row in self._rows if row[1])
        self.summary.setText(f"关节编号顺序   ·   {len(shown)} / {len(self._rows)}" if self._rows else "等待采集端数据")
        self.only.setText(f"仅故障 / 超温  {issues}" if self._rows else "仅故障 / 超温")
        ids = [row[0] for row in shown]
        if ids != self._ids:
            self.table.clearSelection()
            self.table.setCurrentCell(-1, -1)
            self.table.setRowCount(len(shown))
            self._ids = ids
        for n, (idx, issue, values, tooltip) in enumerate(shown):
            for col, value in enumerate(values):
                item = self.table.item(n, col)
                if item is None:
                    item = QTableWidgetItem()
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.table.setItem(n, col, item)
                if item.text() != value:
                    item.setText(value)
                if item.data(Qt.ItemDataRole.UserRole) != issue:
                    item.setData(Qt.ItemDataRole.UserRole, issue)
                    item.setForeground(QColor("#b23632" if issue else "#263751"))
                    item.setBackground(QColor("#fff2f0" if issue else "#f6f9fd" if n % 2 else "#ffffff"))
                if col == 0 and item.toolTip() != tooltip:
                    item.setToolTip(tooltip)

