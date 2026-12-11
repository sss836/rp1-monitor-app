"""Robot test ledger tab: union with the platform and the executor's explicit final submission.

Only the "全部测试完成并上传" decision asks the platform to render the report and send the
Feishu message. Pending items are listed with their original verdict for the executor; the
report distinguishes untested items, retests and reviews and never the word for a failed verdict.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

STATES = {"NEW": "尚未上传", "OPEN": "测试中", "SUBMITTED": "已最终提交", "CLOSED": "已关闭"}
ROBOT_STATES = {
    "synced": "已与机器人档案合并", "created": "已在机器人建立测试档案", "needs_identity": "机器人档案缺失，需确认 SN",
    "cycle_behind": "机器人上有更新的测试轮次", "unsupported_sn": "SN 不支持测试台账", "error": "机器人档案暂不可用",
}


def _label(value, name="cardHint"):
    widget = QLabel(str(value))
    widget.setObjectName(name)
    widget.setWordWrap(True)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


class LedgerReminderDialog(QDialog):
    """Remind the executor of every pending item; generating anyway needs each item ticked."""

    def __init__(self, ledger, parent=None):
        super().__init__(parent)
        self.setWindowTitle("确认全部测试完成并上传")
        self.setModal(True)
        self.setMinimumWidth(560)
        pending = ledger["readiness"]["pending"]
        layout = QVBoxLayout(self)
        self.checks = {}
        if pending:
            layout.addWidget(_label(f"SN {ledger['sn']} 还有 {len(pending)} 个适用项目未通过或未测试：", "cardTitle"))
            for item in pending:
                check = QCheckBox(f"{item['row_key']} {item['name']}（本机结论：{item['verdict']}）")
                check.toggled.connect(self._update)
                self.checks[item["row_key"]] = check
                layout.addWidget(check)
            layout.addWidget(_label("报告会分别列出未测试、需复测和待复核项目。"
                                    "逐项核对后勾选。不适用项目仍单独标明。"))
        else:
            layout.addWidget(_label(f"SN {ledger['sn']} 全部适用项目已通过。", "cardTitle"))
            layout.addWidget(_label("确认后由平台冻结本次记录、生成报告并发布飞书；之后的新记录需再次提交。"))
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("说明（可选，例如待测试项目的原因）")
        self.note.setMaximumHeight(72)
        layout.addWidget(self.note)
        buttons = QDialogButtonBox()
        self.back = buttons.addButton("返回复测" if pending else "返回", QDialogButtonBox.ButtonRole.RejectRole)
        self.proceed = buttons.addButton("仍生成报告" if pending else "生成报告并发布飞书",
                                         QDialogButtonBox.ButtonRole.AcceptRole)
        self.back.setDefault(True)
        self.back.setAutoDefault(True)
        self.proceed.setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self._update()

    def _update(self, *_args):
        self.proceed.setEnabled(all(check.isChecked() for check in self.checks.values()))

    def acknowledged(self):
        return sorted(self.checks)

    def note_text(self):
        return self.note.toPlainText().strip()[:1000]


class LedgerPanel(QWidget):
    """Owned by the platform window; every network action goes through its ``request``."""

    def __init__(self, request, current_sn, parent=None, *, ask=None):
        super().__init__(parent)
        self._request = request
        self._current_sn = current_sn
        self._ask = ask or (lambda ledger: self._ask_dialog(ledger))
        self.ledger = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_label("机器人、各上位机和平台的测试记录按“全部保留、按时间与依据合并”同步；"
                                "只有点击“全部测试完成并上传”后平台才生成报告并发布飞书。"))
        row = QHBoxLayout()
        self.sn = QLineEdit()
        self.sn.setAccessibleName("台账整机SN")
        self.sn.setPlaceholderText("整机 SN（默认当前样品）")
        self.sync_button = QPushButton("同步台账")
        self.sync_button.clicked.connect(self.sync)
        self.final_button = QPushButton("全部测试完成并上传")
        self.final_button.setObjectName("primary")
        self.final_button.clicked.connect(self.finish)
        row.addWidget(self.sn, 1)
        row.addWidget(self.sync_button)
        row.addWidget(self.final_button)
        layout.addLayout(row)
        self.status = _label("尚未同步")
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("整机测试台账")
        self.table.setHorizontalHeaderLabels(("项目", "本机合并结论", "报告显示", "说明"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

    def set_available(self, enabled):
        for widget in (self.sn, self.sync_button, self.final_button):
            widget.setEnabled(enabled)

    def selected_sn(self):
        value = self.sn.text().strip() or (self._current_sn() or "").strip()
        if value and not self.sn.text().strip():
            self.sn.setText(value)
        return value

    def sync(self):
        sn = self.selected_sn()
        if not sn:
            self.status.setText("请先填写整机 SN。")
            return
        self._request("ledger_sync", {"sn": sn}, self.show_ledger)

    def finish(self):
        sn = self.selected_sn()
        if not sn:
            self.status.setText("请先填写整机 SN。")
            return
        self._request("ledger_sync", {"sn": sn}, self._review)

    def _review(self, value):
        self.show_ledger(value)
        ledger = self.ledger
        if ledger["unsent"]:
            self.status.setText(f"仍有 {ledger['unsent']} 条记录未上传平台，请联网后重试。")
            return
        if ledger["cycle_state"] == "CLOSED":
            self.status.setText("该 SN 最近一轮测试已关闭；返修复测须由测试管理员在平台开启新轮次。")
            return
        if ledger["readiness"]["hard_blockers"]:
            names = "、".join(item["row_key"] for item in ledger["readiness"]["hard_blockers"])
            self.status.setText(f"{names} 有不同上位机互相未知的人工结论。请在本机重新确认该项结果，同步后再提交。")
            return
        decision = self._ask(ledger)
        if decision is None:
            self.status.setText("已返回，未生成报告。")
            return
        acknowledged, note = decision
        self._request("ledger_final_submit", {"sn": ledger["sn"], "acknowledged_rows": acknowledged, "note": note},
                      self._submitted)

    def _ask_dialog(self, ledger):
        dialog = LedgerReminderDialog(ledger, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.acknowledged(), dialog.note_text()

    def _submitted(self, value):
        receipt = value.get("receipt") or {}
        if value.get("ledger"):
            self.show_ledger(value)
        self.status.setText(f"已最终提交第 {receipt.get('revision', '?')} 版：整机结论“{receipt.get('overall', '')}”。"
                            "平台正在生成报告并发布飞书，可在大屏或平台查看发送结果。")

    def show_ledger(self, value):
        ledger = value.get("ledger") or {}
        if not ledger:
            return
        self.ledger = ledger
        robot = (ledger.get("last_sync") or {}).get("robot") or {}
        parts = [f"轮次 {ledger['cycle_id']} · {STATES.get(ledger['cycle_state'], ledger['cycle_state'])}",
                 f"{ledger['event_count']} 条记录", f"未上传 {ledger['unsent']} 条",
                 f"若现在提交：{ledger['overall_if_submitted']}"]
        if robot:
            parts.append("机器人：" + ROBOT_STATES.get(robot.get("state"), robot.get("state", "")))
        problems = list(ledger.get("problems") or ())
        if robot.get("message"):
            problems.append(robot["message"])
        self.status.setText(" · ".join(parts) + ("\n" + "\n".join(problems) if problems else ""))
        warnings = {item["row_key"]: item["warning"] for item in ledger.get("warnings", ())}
        blockers = {item["row_key"] for item in ledger["readiness"]["hard_blockers"]}
        self.table.setRowCount(len(ledger["rows"]))
        for index, line in enumerate(ledger["rows"]):
            note = "须裁决" if line["row_key"] in blockers else warnings.get(line["row_key"], "")
            if not line["applicable"]:
                note = note or "该机型不适用"
            for column, content in enumerate((f"{line['row_key']} {line['name']}", line["original"],
                                              line["display"], note)):
                self.table.setItem(index, column, QTableWidgetItem(content))
