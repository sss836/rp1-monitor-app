"""Operator-triggered Wi-Fi tests. No changes to the computer's Wi-Fi settings."""
import logging
import threading
import time
from datetime import datetime, timezone

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from . import wifi_session
from .factory_board_profile import environment_of
from .factory_test_catalog import WIFI_CASES
from .logging_setup import new_incident, registry, scrub
from .wifi_device import ap_name
from .wifi_results import inventory_text, summary


def incident(exc):
    number = new_incident()
    logging.getLogger(__name__).error("Wi-Fi incident=%s type=%s", number, type(exc).__name__, exc_info=exc)
    detail = scrub(str(exc))[:170] if isinstance(exc, ValueError) else type(exc).__name__
    return f"{detail}（诊断编号 {number}）"


class WifiWorker(QThread):
    progress = Signal(str, bool)

    def __init__(self, dialog, context, request, password, result):
        super().__init__(dialog)
        self.context = context
        self.request = request
        self.password = password
        self.result = result
        self.cancel = threading.Event()
        self.confirm = threading.Event()

    def run(self):
        with registry.using(self.password, self.request.get("secret")):
            try:
                wifi_session.run(self.context, self.request, self.password, self.result,
                                 self.cancel, self.confirm, self.progress.emit)
            except Exception as exc:
                self.result["error"] = incident(exc)
            finally:
                self.password = ""
                self.request.clear()


class WifiDialog(QDialog):
    def __init__(self, host, code):
        super().__init__(host)
        self.host = host
        self.code = code
        self.worker = None
        self.session = host.image_session()
        self.epoch = host._wifi_epoch
        self.image = wifi_session.selected_image(host)
        self.setWindowTitle(f"{code} · {WIFI_CASES[code]} · 仅 2.0.5")
        self.resize(790, 510)
        body = QVBoxLayout(self)
        sn = self.session[0]
        self.sta = code == "SYS-014"
        self.identity_label = QLabel()
        self.identity_label.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.identity_label)
        note = QLabel("机器人临时连接 WPA2 工位网络。测试后移除临时连接，核对原连接。" if self.sta else
                      f"测试热点 {ap_name(sn)}　·　请在系统设置中自行选择电脑网卡，使用机器人原热点密码连接。\n"
                      "保持网线连接。结束后机器人关闭测试热点，请自行核对电脑网络。")
        note.setWordWrap(True)
        body.addWidget(note)
        form = QFormLayout()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        if self.sta:
            self.ssid = QComboBox()
            self.ssid.setPlaceholderText("请选择机器人搜到的 Wi-Fi")
            self.ssid.setMinimumContentsLength(30)
            self.ssid.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            self.rescan = QPushButton("重新搜索")
            self.rescan.setAutoDefault(False)
            self.rescan.clicked.connect(lambda: self.start("scan"))
            chooser = QHBoxLayout()
            chooser.addWidget(self.ssid, 1)
            chooser.addWidget(self.rescan)
            self.secret = QLineEdit()
            self.secret.setEchoMode(QLineEdit.EchoMode.Password)
            self.ssid.currentIndexChanged.connect(self.secret.clear)
            form.addRow("Wi-Fi 名称", chooser)
            form.addRow("工位 Wi-Fi 密码", self.secret)
        self.password.setPlaceholderText("用于临时切换机器人网络，仅执行时需要")
        form.addRow("机器人 SSH / sudo 密码", self.password)
        body.addLayout(form)
        self.message = QLabel("凭据仅本次使用。读取网卡不会切换网络。")
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.message)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        body.addWidget(self.output, 1)
        actions = QHBoxLayout()
        body.addLayout(actions)

        def button(name, fn):
            b = QPushButton(name)
            b.setAutoDefault(False)
            b.clicked.connect(fn)
            actions.addWidget(b)
            return b

        self.inspect = button("读取两端网卡", lambda: self.start("inventory"))
        self.begin = button("连接工位 Wi-Fi 并测试" if self.sta else "开启测试热点",
                            lambda: self.start("sta" if self.sta else "ap"))
        self.verify = button("已连接，核对并测速", self.connected)
        self.verify.hide()
        self.close_button = button("关闭", self.reject)
        self.watch = QTimer(self)
        self.watch.setInterval(400)
        self.watch.timeout.connect(self.check_session)
        if self.sta:
            self.ssid.currentIndexChanged.connect(self.selection_changed)
        self._show_identity()
        if not self.image:
            task = "核验并搜索" if self.sta else "核验并读取网卡"
            self.message.setText(f"请保持网线连接，输入机器人 SSH 密码，点击「{task}」。核验阶段不切换网络。")
            self.password.setPlaceholderText("使用当前已绑定的机器人和 SSH 指纹")
        elif self.sta:
            self.start("scan")

    def _show_identity(self):
        sn, robot, _ = self.session
        version = self.image["version"] if self.image else "执行前核验镜像"
        self.identity_label.setText(f"样品 {sn}　·　机器人 {robot}　·　{version}")
        self.inspect.setText("读取两端网卡" if self.image else "核验并读取网卡")
        if self.sta:
            self.rescan.setText("重新搜索" if self.image else "核验并搜索")
            self.selection_changed(self.ssid.currentIndex())
        else:
            self.begin.setEnabled(bool(self.image))

    def selection_changed(self, index):
        self.begin.setEnabled(bool(self.image and not self.worker and index >= 0
                                   and self.ssid.model().item(index).isEnabled()))

    def check_session(self):
        if self.worker and (self.host.image_session() != self.session or self.host._wifi_epoch != self.epoch
                            or not wifi_session.can_open(self.host)
                            or (self.image and self.image != wifi_session.selected_image(self.host))
                            or time.monotonic() - (self.host.live_frame_received or 0) > 5):
            self.reject()

    def start(self, action):
        if self.worker:
            return
        try:
            current = wifi_session.selected_image(self.host)
            if (self.host.image_session() != self.session or self.host._wifi_epoch != self.epoch
                    or not wifi_session.can_open(self.host) or (self.image and self.image != current)
                    or self.host.busy or self.host.closing):
                raise ValueError("会话已变化或当前工位忙，请重新核对 2.0.5 镜像")
            self.image = current
            if not current and action not in ("inventory", "scan"):
                raise ValueError("请先通过网线核验镜像")
            context = self.host.motor_maintenance_context() or {}
            self.host.validate_motor_maintenance_context(context)
            sn, robot, stream = self.session
            request = dict(action=action, sn=sn, image=self.image)
            if action == "sta":
                request.update(ssid=self.ssid.currentData(), secret=self.secret.text())
                if not request["ssid"] or not request["secret"]:
                    raise ValueError("请选择 Wi-Fi 并输入该网络的密码")
            result = dict(sn=sn, robot_id=robot, stream_id=stream, source_kind="ros2",
                          started=datetime.now(timezone.utc).isoformat(), image=self.image,
                          report_id=self.host.wifi_report_id)
            if action in ("ap", "sta"):
                env = self.host.wifi_environment or environment_of(self.host.image_reading)
                result.update(code=self.code, environment={k: env[k] for k in ("image", "runtime")})
            credential = self.password.text()
            if not self.image and not context.get("tunnel") and not credential:
                raise ValueError("请输入机器人 SSH 密码核验镜像")
            if action in ("ap", "sta") and not credential:
                raise ValueError("请输入机器人 SSH / sudo 密码")
            self.worker = WifiWorker(self, context, request, credential, result)
        except Exception as exc:
            self.message.setText(incident(exc))
            return
        if action in ("ap", "sta"):
            self.password.clear()
        if self.sta:
            self.rescan.setEnabled(False)
            self.ssid.setEnabled(False)
            self.secret.setEnabled(False)
            if action in ("sta", "scan"):
                self.secret.clear()
            if action == "scan":
                self.ssid.clear()
        self.output.clear()
        self.message.setText("正在用机器人 wlan0 搜索附近的 Wi-Fi…" if action == "scan" else
                             "正在核对有线路径、实机身份与两个镜像版本文件…")
        self.close_button.setText("取消测试" if action in ("ap", "sta") else "取消读取")
        self.inspect.setEnabled(False)
        self.begin.setEnabled(False)
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.completed)
        self.watch.start()
        self.worker.start()

    def update_progress(self, note, wait):
        if self.worker and not self.worker.cancel.is_set() and not (wait and self.worker.confirm.is_set()):
            self.message.setText(note)
            self.verify.setVisible(wait)
            if wait:
                self.output.setPlainText("启动时的网卡快照（当前接入状态见上方）\n" + inventory_text(self.worker.result))

    def connected(self):
        if self.worker and not self.worker.cancel.is_set() and not self.verify.isHidden():
            self.check_session()
            if self.worker.cancel.is_set():
                return
            self.verify.hide()
            self.worker.confirm.set()
            self.message.setText("核对电脑所选网卡、租约、热点与有线路径…")

    def completed(self):
        self.watch.stop()
        self.check_session()
        worker = self.worker
        data = worker.result
        self.worker = None
        worker.deleteLater()
        self.verify.hide()
        self.inspect.setEnabled(True)
        if self.sta:
            self.rescan.setEnabled(True)
            self.ssid.setEnabled(True)
            self.secret.setEnabled(True)
        if not self.image and data.get("environment") and not worker.cancel.is_set() and not data.get("error"):
            try:
                self.host.validate_motor_maintenance_context(worker.context)
                self.host.bind_wifi_read(self.session, data["environment"], data["image"])
                self.image = wifi_session.selected_image(self.host)
                self.epoch = self.host._wifi_epoch
            except Exception as exc:
                data["error"] = incident(exc)
        self._show_identity()
        self.close_button.setText("关闭")
        self.close_button.setEnabled(True)
        if "networks" in data and not worker.cancel.is_set() and not data.get("error"):
            for row in data["networks"]:
                band = "5 GHz" if row["freq"] >= 5000 else "2.4 GHz"
                label = f"{row['ssid']}    {band} · {row['signal']}% · {row['security'] or '开放'}"
                self.ssid.addItem(label, row["ssid"])
                if not row["supported"]:
                    item = self.ssid.model().item(self.ssid.count() - 1)
                    item.setEnabled(False)
                    item.setText(label + "（暂不支持）")
            self.ssid.setCurrentIndex(-1)
            count = self.ssid.count()
            self.begin.setEnabled(False)
            self.message.setText(f"机器人搜到 {count} 个网络。请选择 Wi-Fi 并输入密码，仅支持 WPA2 个人网络。"
                                 if count else "机器人未搜到可见网络，请重新搜索。")
            self.output.setPlainText(inventory_text(data))
            return
        if "code" not in data:
            self.message.setText("读取已取消" if worker.cancel.is_set() else data.get("error", "已读取两端网卡"))
            self.output.setPlainText(inventory_text(data))
            return
        data["status"] = ("已中断" if worker.cancel.is_set() else
                          "未完成" if data.get("error") or not data.get("restored") else
                          "有丢包" if any(data.get(k, {}).get("sent") != data.get(k, {}).get("received")
                                        for k in ("gateway", "idle", "up", "down", "recovery")) else
                          "待复核" if "sta" in data and not data.get("gateway") else "已测量")
        self.output.setPlainText(summary(data) + "\n\n启动时的网卡快照\n" + inventory_text(data))
        try:
            self.host.store.save_wifi(data)
            self.host.workbench.show_environment()
            self.message.setText(f"{data['status']} · 本轮已保存到 {data['sn']}，性能由人员复核。"
                                 if data.get("restored") else f"{data['status']} · 恢复未确认，请核对机器人网络。")
        except Exception as exc:
            self.message.setText("记录未保存，" + incident(exc))

    def reject(self):
        if self.worker:
            self.worker.cancel.set()
            self.verify.hide()
            self.close_button.setEnabled(False)
            self.message.setText("正在取消并等待主控回执，请保持网线连接…")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)


def open_wifi(host, code, *, history=False):
    if not wifi_session.can_open(host) or host.busy or host.closing or host.wifi_dialog:
        return
    if history:
        dialog = QDialog(host)
        dialog.setWindowTitle(code + " · 本地复测记录")
        dialog.resize(800, 520)
        output = QPlainTextEdit()
        output.setReadOnly(True)
        QVBoxLayout(dialog).addWidget(output)
        def origin(row):
            current = (row.get("image") == wifi_session.selected_image(host)
                       and row.get("report_id") == host.wifi_report_id
                       and row.get("robot_id") == host.image_session()[1]
                       and (host.wifi_report_id or row.get("stream_id") == host.image_session()[2]))
            return ("本轮" if current else "历史") + " · " + row.get("image", {}).get("uuid", "无 UUID")

        output.setPlainText("\n\n".join(f"{origin(r)} · {r['saved']} · {r['status']}\n{summary(r)}"
                                         for r in host.store.wifi_history(host.sn) if r["code"] == code)
                            or "该样品尚无记录。")
    else:
        dialog = WifiDialog(host, code)
    host.wifi_dialog = dialog
    try:
        dialog.exec()
    finally:
        host.wifi_dialog = None
        dialog.deleteLater()
