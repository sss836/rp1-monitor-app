"""Show both registries even when the station cannot create a relay."""

from pydantic import SecretStr
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QLabel,
    QVBoxLayout,
)


def _label(value, style=""):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(value or "未登记")
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setStyleSheet(style)
    return label


class IdentityDialog(QDialog):
    def __init__(self, report, parent=None, *, blocked=""):
        super().__init__(parent)
        self.setWindowTitle("核对机器人身份")
        self.setMinimumWidth(660)
        self.setStyleSheet("QDialog {background:white}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)
        layout.addWidget(_label("身份不一致，连接已暂停", "font-size:18px;font-weight:600;color:#162e50"))
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        for i, text in enumerate(("核对项目", "机器人测试档案", "采集端登记")):
            grid.addWidget(_label(text, "color:#385476;font-weight:600;padding:6px"), 0, i)
        self.cells = {}
        for i, (key, title) in enumerate((("robot_id", "机器人编号"), ("sn", "样品 SN")), 1):
            grid.addWidget(_label(title, "padding:6px;color:#385476"), i, 0)
            different = report["archive_" + key] != report[key]
            style = ("color:#b42318;background:#fff1f0;font-weight:600" if different
                     else "color:#142441;background:#f1f5fa")
            for col, field in enumerate(("archive_" + key, key), 1):
                cell = _label(report[field], "padding:10px;border-radius:5px;" + style)
                self.cells[field] = cell
                grid.addWidget(cell, i, col)
        layout.addLayout(grid)
        ids_match = report["archive_robot_id"] == report["robot_id"]
        if not ids_match:
            blocked = "机器人编号不同，禁止跨机合并。请返回设备设置，核对 SSH 地址、主控和机身编号。"
        elif not report["sn"]:
            blocked = "采集端未登记 SN。请核对铭牌与档案后，在「机器人采集端管理」补登记。"
        self.choice = QComboBox()
        self.choice.addItem("按铭牌选择完整正式 SN，先核对平台登记", None)
        if not blocked:
            for name, key in (("测试档案", "archive_sn"), ("采集端", "sn")):
                self.choice.addItem(f"{name}　{report[key]}", report[key])
            layout.addWidget(self.choice)
        layout.addWidget(_label(blocked or "红色表示两侧登记不同。核对阶段只读取平台与机器人。"
                                "确认同一台整机后，下一步还需手输铭牌 SN 和更正原因。"
                                "换机、换样或历史归属不清时请取消。", "color:#465e7d"))
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        cancel.setDefault(True)
        cancel.setObjectName("secondary")
        self.proceed = buttons.addButton("核对正式 SN", QDialogButtonBox.ButtonRole.AcceptRole)
        self.proceed.setObjectName("primary")
        self.proceed.setAutoDefault(False)
        self.proceed.setEnabled(False)
        self.proceed.setVisible(not blocked)
        self.choice.currentIndexChanged.connect(
            lambda: self.proceed.setEnabled(bool(self.choice.currentData())))
        if blocked:
            self.manage = buttons.addButton("返回核对连接" if not ids_match else "返回设备设置",
                                            QDialogButtonBox.ButtonRole.ActionRole)
            self.manage.clicked.connect(lambda: self.done(2))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def show_conflict(window, result, current):
    from .desktop_ledger import SerialReviewDialog
    from .desktop_maintenance import blocker

    def permitted():
        return (hasattr(window, "_valid_session") and window._valid_session()
                and window.session.get("system") == "MFG" and window.session.get("can_submit_factory"))

    report = result["conflict"]
    blocked = result.get("blocked") or ("" if permitted() else "请登录有整机提交权限的量产账号，再重新连接核对。")
    dialog = IdentityDialog(report, window, blocked=blocked)
    selection = dialog.exec()
    selected_sn = dialog.choice.currentData()
    dialog.deleteLater()
    if not current():
        return
    if selection == 2:
        if not report["sn"] and report["archive_robot_id"] == report["robot_id"] and not result.get("blocked"):
            window._show_collector_manager(None)
        else:
            window.ssh_target.setFocus()
            window.ssh_target.selectAll()
        return
    if selection != QDialog.DialogCode.Accepted or blocked or not selected_sn:
        return
    session = window.session.get("generation")
    epoch = window._source_epoch
    password = SecretStr(window.ssh_password.text())
    payload = dict(sn=selected_sn, conflict=report, host_pin=result["host_pin"],
                   target=window.ssh_target.text(), password=password)

    def valid():
        if not current():
            return False
        if (not permitted() or window.session.get("generation") != session or window._source_epoch != epoch
                or password.get_secret_value() != window.ssh_password.text()):
            window.connection_label.setText("账号、连接或凭据已变化，请重新连接核对。")
            return False
        reason = blocker(window)
        if reason:
            window.connection_label.setText(reason + "，请处理后重新连接核对。")
        return not reason

    def finished(value):
        if not current():
            return
        if value.get("corrected_sn") == payload["sn"]:
            if password.get_secret_value() == window.ssh_password.text():
                window.ssh_password.clear()
            window.connection_label.setText(
                f"已更正为 {payload['sn']}，原记录保留。请重新输入密码连接，并在整机测试中同步台账。")
            return
        if not valid():
            return
        check = value.get("identity_check")
        if not check or check.get("primary") != payload["sn"] or check.get("robot") != report["robot_id"]:
            window.connection_label.setText("核对结果不匹配，请重新连接。")
            return
        confirm = SerialReviewDialog(check, window)
        try:
            if confirm.exec() != QDialog.DialogCode.Accepted:
                if current():
                    window.connection_label.setText("更正未提交，请重新连接核对。")
            elif valid():
                submit(dict(payload, controller_confirmation=confirm.confirmation()), "正在更正并核对同步结果…")
        finally:
            confirm.deleteLater()

    def submit(request, label):
        if window.request("ledger_identity_review", request, finished):
            window.connection_label.setText(label)
        else:
            window.connection_label.setText("未启动核对，请检查账号和后台任务后重试。")

    if valid():
        submit(payload, "正在核对铭牌、平台与实机记录，尚未提交更正…")
