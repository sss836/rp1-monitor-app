"""One short, optional follow-up to a confirmed recording end."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from . import mtbf_result
from .mtbf_events import ACTIONS


def _choices(parent, labels):
    group = QButtonGroup(parent)
    layout = QHBoxLayout()
    for index, title in enumerate(labels):
        button = QRadioButton(title)
        group.addButton(button, index)
        layout.addWidget(button)
    layout.addStretch()
    return group, layout


class ResultDialog(QDialog):
    def __init__(self, row, duration, submit, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("MTBF 运行段登记")
        self.setMinimumWidth(510)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        info = QLabel(f"{row['state_label']}  ·  {ACTIONS.get(row['action'], '待确认')}  ·  {duration}\n"
                      f"SN {row['sn'] or '未登记'}  ·  {row['robot_id']}  ·  段号 {row['segment_id'][:8]}")
        info.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(info)
        title = QLabel("本次记录是否存在问题？")
        title.setStyleSheet("font-size:17px;font-weight:600")
        layout.addWidget(title)
        self.issue, choices = _choices(self, ("不存在问题", "存在问题"))
        layout.addLayout(choices)
        self.fields = QWidget()
        form = QFormLayout(self.fields)
        form.setContentsMargins(0, 0, 0, 0)
        self.cause = QComboBox()
        self.cause.addItems(mtbf_result.CAUSES)
        self.cause.setPlaceholderText("请选择原因")
        self.cause.setCurrentIndex(-1)
        form.addRow("问题原因", self.cause)
        self.phenomenon = QPlainTextEdit()
        self.phenomenon.setPlaceholderText("描述中断前后的动作和故障表现")
        self.phenomenon.setFixedHeight(78)
        form.addRow("故障现象", self.phenomenon)
        self.log = QPlainTextEdit()
        self.log.setPlaceholderText("粘贴故障日志，可留空。请勿填写密码或令牌")
        self.log.setFixedHeight(90)
        form.addRow("故障日志", self.log)
        if row.get("fault_count"):
            evidence = QLabel(f"已关联本段 {row['fault_count']} 条日志及标记，可在事件详情查看。")
            evidence.setWordWrap(True)
            evidence.setTextFormat(Qt.TextFormat.PlainText)
            evidence.setToolTip("\n".join(event["message"] for event in row["faults"]))
            form.addRow("", evidence)
        self.repair, repairs = _choices(self.fields, ("否", "是"))
        form.addRow("是否需要维修", repairs)
        self.fields.hide()
        layout.addWidget(self.fields)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setStyleSheet("color:#a52625")
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        self.later = QPushButton("稍后登记")
        self.later.clicked.connect(self.reject)
        self.save = QPushButton("保存记录")
        self.save.setObjectName("primary")
        self.save.clicked.connect(lambda: self._save(submit))
        buttons.addStretch()
        buttons.addWidget(self.later)
        buttons.addWidget(self.save)
        layout.addLayout(buttons)
        self.issue.idToggled.connect(self._toggle)

    def _toggle(self, index, checked):
        if checked:
            self.fields.setVisible(index == 1)
            self.message.clear()
            self.adjustSize()

    def _save(self, submit):
        data = {}
        if self.issue.checkedId() >= 0:
            data["has_issue"] = self.issue.checkedId() == 1
        if data.get("has_issue"):
            data.update(cause=self.cause.currentText(), phenomenon=self.phenomenon.toPlainText(),
                        log=self.log.toPlainText(), repair={0: False, 1: True}.get(self.repair.checkedId()))
        try:
            answer = mtbf_result.validate(data)
        except ValueError as error:
            self.message.setText(str(error))
            return
        self.message.setText("正在保存…")
        if not submit(answer):
            self.message.setText("保存请求未发出，请稍后重试。")
