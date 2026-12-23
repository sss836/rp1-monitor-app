"""Software release status, download progress and manual installation handoff."""

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .software_update import Release, StagedRelease
from .update_commands import install_command
from .update_preflight import preflight


class SoftwareUpdateDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle("软件更新")
        self.window = window
        self.release = self.cached = None
        self.last_check = ""
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs)
        content = QWidget()
        updates = QVBoxLayout(content)
        tabs.addTab(content, "软件更新")
        self.details = QLabel("请登录后检查更新。")
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        updates.addWidget(self.details)
        self.progress = QProgressBar()
        updates.addWidget(self.progress)
        for label, method, name in (("检查更新", self.check, "check_button"), ("下载", self.download, "download_button"),
                                    ("取消下载", self.cancel, "cancel_button"), ("安装前检查", self.inspect, "inspect_button"),
                                    ("复制升级并重开命令", self.copy_command, "copy_button"), ("打开下载目录", self.open_folder, "folder_button")):
            widget = QPushButton(label)
            widget.clicked.connect(method)
            updates.addWidget(widget)
            setattr(self, name, widget)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        updates.addWidget(self.status)
        self.about = QLabel()
        self.about.setTextFormat(Qt.TextFormat.PlainText)
        self.about.setWordWrap(True)
        tabs.addTab(self.about, "关于")
        self.timer = QTimer(self)
        self.timer.setInterval(4 * 3600 * 1000)
        self.timer.timeout.connect(self.check)
        self.progress_timer = QTimer(self)
        self.progress_timer.setInterval(150)
        self.progress_timer.timeout.connect(self.poll)
        self.reset()

    def reset(self):
        self.timer.stop()
        self.progress_timer.stop()
        self.cached = self.release = None
        self.download_button.setEnabled(False)
        for button in (self.copy_button, self.folder_button, self.inspect_button, self.cancel_button):
            button.setEnabled(False)
        self.details.setText("请登录后检查更新。")
        self.status.clear()
        self.progress.setValue(0)
        self.about.setText(f"当前运行版本 {__version__}")
        self.window.version_button.setText("软件更新")
        self.window.version_button.setStyleSheet("")

    def check(self):
        if not self.window._valid_session():
            return
        if self.window.platform_worker is not None:
            QTimer.singleShot(1000, self.check)
            return
        self.timer.start()
        self.window.request("update_check", {}, self.checked)

    def checked(self, value):
        self.release = value.get("release")
        self.last_check = value["checked_at"]
        self.cached = None
        self.copy_button.setEnabled(False)
        self.inspect_button.setEnabled(False)
        self.folder_button.setEnabled(False)
        self.download_button.setEnabled(bool(self.release))
        channel = "量产" if self.window.session.get("system") == "MFG" else "研发"
        label = "当前版本已是最新"
        if self.release:
            r = self.release
            label = f"有新版本 {r['version']}"
            self.details.setText(f"{channel}通道 · {label}\n{r['published_at']} · {r['size_bytes']} 字节\n{r['notes']}")
        else:
            self.details.setText(channel + "通道 · " + label)
        blocked = value["upload_allowed"] is False
        self.window.version_button.setStyleSheet("color:#a52625;font-weight:bold" if blocked else "")
        self.window.version_button.setText("软件更新 · 版本过低" if blocked else "软件更新 · 有新版" if self.release else "软件更新")
        cached = value["staged"]
        cache_text = "\n".join(r["release"]["version"] for r in cached) or "无"
        from .motor_firmware_remote import FIRMWARE

        minimum = value.get("min_supported_version") or "平台未指定"
        permission = "低于最低版本，保留本机任务，升级后补传" if blocked else "当前版本允许上传"
        self.about.setText(
            f"当前运行版本 {__version__}  ·  {channel}通道\n最低上传版本 {minimum}  ·  {permission}\n"
            f"MANIFEST 摘要 {value['manifest_digest']}\n上次检查 {self.last_check}\n缓存版本 {cache_text}（缓存不代表已安装）\n"
            f"随包电机固件 {FIRMWARE['version']}，实机版本请在固件检查中读取。\n"
            "采集端需单独核对，部署提交号见 SYS-001。更新上位机不会自动刷写机器人。")
        self.details.setText(self.details.text() + f"\n最低上传版本 {minimum}  ·  {permission}")
        for entry in cached:
            if entry["release"] == self.release:
                self.downloaded(entry)
                break

    def download(self):
        if self.release and self.window.request("update_stage", {"release": self.release}, self.downloaded):
            self.cancel_button.setEnabled(True)
            self.download_button.setEnabled(False)
            self.status.setText("正在下载并校验软件包。")
            self.progress_timer.start()

    def poll(self):
        progress = getattr(self.window.platform_service, "update_progress", None)
        if progress and progress[1]:
            self.progress.setValue(int(100 * progress[0] / progress[1]))
        if self.window.platform_worker is None:
            self.progress_timer.stop()
            self.cancel_button.setEnabled(False)
            if not self.cached:
                self.status.setText(self.window.platform_notice.text())
                self.download_button.setEnabled(bool(self.release))

    def downloaded(self, value):
        self.cached = StagedRelease(Release(**value["release"]), Path(value["path"]), Path(value["cache_root"]))
        self.progress.setValue(100)
        self.status.setText("已校验并缓存到 " + str(self.cached.path))
        self.inspect_button.setEnabled(True)
        self.folder_button.setEnabled(True)
        self.cancel_button.setEnabled(False)

    def cancel(self):
        if getattr(self.window, "_request_action", None) == "update_stage":
            self.window.cancel_platform_task()

    def inspect(self):
        blockers = preflight(self.window)
        self.copy_button.setEnabled(bool(self.cached and not blockers))
        self.status.setText("\n".join(b.reason + " · " + b.action for b in blockers)
                            or "请复制命令，保存并关闭所有工作台，再在桌面终端执行。安装校验成功后会自动打开新版。")
        return not blockers

    def copy_command(self):
        if self.cached and self.inspect():
            args = getattr(self.window, "_desktop_args", None)
            QApplication.clipboard().setText(install_command(self.cached, factory=getattr(args, "factory", False)))
            self.status.setText("命令已复制。请先粘贴到终端，保存并关闭所有工作台后再按回车。安装成功后会自动打开新版。")

    def open_folder(self):
        if self.cached:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.cached.path.parent)))

    def reject(self):
        self.cancel()
        super().reject()
