"""One explicitly requested local mirror shared by device settings and SYS-016."""
import logging
import sys

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from . import head_mirror, head_versions
from .logging_setup import new_incident


class HeadMirror(QObject):
    changed = Signal()
    process = None
    opening = False
    message = ""

    def open(self, address):
        if self.opening:
            return
        self.stop()
        try:
            self.address = head_versions.head_ip(address)
        except ValueError as error:
            self._fail(str(error), error)
            return
        self.process = proc = QProcess(self)
        self.opening = True
        self.message = "正在连接头板…"
        self.changed.emit()
        proc.setStandardInputFile(QProcess.nullDevice())
        # The launcher emits its own fixed progress lines on stdout. Do not log device output.
        proc.setStandardErrorFile(QProcess.nullDevice())
        proc.readyReadStandardOutput.connect(lambda: self._progress(proc))
        proc.finished.connect(lambda code, status: self._finished(proc, code, status))
        proc.errorOccurred.connect(lambda error: self._error(proc, error))
        self.timer = QTimer(proc)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self._timeout(proc))
        self.timer.start(50000)
        proc.start(sys.executable, ["-I", head_mirror.__file__, "--toolkit", self.address])

    def _progress(self, proc):
        while proc is self.process and proc.canReadLine():
            line = bytes(proc.readLine()).decode("utf-8", "replace").strip()
            if line == head_mirror.CASTING:
                self.timer.stop()
                self.opening = False
                self.message = f"{self.address} · 在投屏窗口用鼠标点「设备功能」"
            elif line:
                self.message = line
            self.changed.emit()

    def _finished(self, proc, code, status):
        if proc is not self.process:
            return
        self._progress(proc)
        if code or status != QProcess.ExitStatus.NormalExit or self.opening:
            error = (self.message.removeprefix("错误 · ") if self.message.startswith("错误 · ")
                     else "投屏已中断，请检查头板连接后重新打开")
            self._fail(error)
        else:
            self.stop()

    def _timeout(self, proc):
        if proc is self.process and self.opening:
            self._fail("投屏启动超时，请检查头板连接")

    def _error(self, proc, error):
        if proc is self.process and error == QProcess.ProcessError.FailedToStart:
            self._fail("工位无法启动投屏组件，请检查上位机安装")

    def _fail(self, message, error=None):
        incident = new_incident()
        logging.getLogger("rp1.factory").error("head.mirror %s", message, extra={"incident": incident},
                                             exc_info=error)
        self._close_process()
        self.message = f"{message}（诊断编号 {incident}）"
        self.changed.emit()

    def _close_process(self):
        proc, self.process = self.process, None
        self.opening = False
        if proc is not None:
            self.timer.stop()
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.terminate()
                if not proc.waitForFinished(350):
                    proc.kill()
                    proc.waitForFinished(500)
            proc.deleteLater()

    def stop(self):
        if self.process is not None:
            self._close_process()
            self.message = "已关闭本地投屏。退出头板工具箱后恢复表情。"
            self.changed.emit()


class MirrorControls(QWidget):
    def __init__(self, session, address=None):
        super().__init__()
        self.session = session
        self.address = address
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.open_button = QPushButton("投屏并打开工具箱")
        self.open_button.setToolTip("用电脑鼠标操作头板。打开工具箱会暂停表情，退出工具箱后恢复。")
        self.open_button.clicked.connect(self._open)
        self.close_button = QPushButton("关闭投屏")
        self.close_button.clicked.connect(session.stop)
        self.status = QLabel()
        self.status.setObjectName("workbenchHelp")
        self.status.setWordWrap(True)
        for button in (self.open_button, self.close_button):
            button.setObjectName("workbenchQuiet" if address is not None else "secondary")
            layout.addWidget(button)
        self.open_button.setObjectName("workbenchPrimary" if address is not None else "primary")
        layout.addWidget(self.status, 1)
        session.changed.connect(self.refresh)
        self.refresh()

    def _open(self):
        self.session.open(self.address.text() if self.address is not None else head_versions.HEAD_IP)

    def refresh(self):
        session = self.session
        self.open_button.setEnabled(not session.opening)
        self.close_button.setVisible(session.process is not None)
        self.close_button.setText("取消连接" if session.opening else "关闭投屏")
        self.open_button.setText("重新投屏" if session.process is not None and not session.opening else "投屏并打开工具箱")
        hint = ("使用上方头板 IP。三板互通只测有线，自动保存版本和结果。" if self.address is not None
                else f"有线头板 {head_versions.HEAD_IP} · 无需先连接主控")
        self.status.setText(session.message or hint)
