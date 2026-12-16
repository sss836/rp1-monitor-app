"""Read-only Qt view of the UI and station's bounded diagnostic histories."""
import hashlib
import json
import logging
import platform
import re
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)
from websockets.sync.client import connect

from . import __version__
from .desktop import Reader
from .logging_setup import ErrorThrottle, hub, new_incident, registry, scrub, source_for

COLUMNS = (("时间", "ts"), ("级别", "level"), ("来源", "source"), ("机器人", "robot_id"),
           ("SN", "sn"), ("事件", "event"), ("消息", "message"), ("诊断编号", "incident"))
SOURCES = {"desktop": "上位机界面", "station": "电脑后台", "relay": "relay", "platform": "平台同步"}
DB_URL = re.compile(r"(?i)postgres(?:ql)?(?:\+\w+)?://[^\s\"']+")


def export_bundle(destination, directories, summary, budget=50 * 1024**2):
    manifest = Path(__file__).resolve().parents[2] / "MANIFEST.sha256"
    if not manifest.is_file():
        manifest = Path("/opt/rp1-monitor-app/source/MANIFEST.sha256")
    info = {"version": __version__, "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()
            if manifest.is_file() else None, "uname": list(platform.uname()),
            "python": platform.python_version(), "status": summary}
    def safe(value):
        if isinstance(value, dict):
            return {scrub(k): ("***" if re.search(r"(?i)(password|passwd|secret|token|api[_-]?key|authorization|cookie|csrf|sudo|database_url)", k)
                               else safe(v)) for k,v in value.items()}
        if isinstance(value, list):
            return [safe(v) for v in value]
        return DB_URL.sub("***", scrub(value)) if isinstance(value, str) else value
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("summary.json", json.dumps(safe(info), ensure_ascii=False))
        files = [p for directory in set(directories) for p in Path(directory).glob("*.jsonl*")
                 if re.fullmatch(r"(?:desktop|cli|relay|station)\.jsonl(?:\.\d+)?", p.name)
                 and not p.is_symlink() and p.is_file()]
        for number, path in enumerate(sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)):
            size = path.stat().st_size
            remaining = min(budget, size)
            if remaining == 0:
                continue
            with path.open("rb") as log, archive.open(f"logs/{number}-{path.name}", "w") as member:
                log.seek(size - remaining)
                if size > remaining:
                    log.readline(remaining)
                while log.tell() < size:
                    line = log.readline(size - log.tell())
                    try:
                        item = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(item, dict):
                        member.write((json.dumps(safe(item), ensure_ascii=False) + "\n").encode())
            budget -= remaining
            if budget <= 0:
                break


class LogModel(QAbstractTableModel):
    def __init__(self, capacity=20000):
        super().__init__()
        self.capacity = capacity
        self.rows = []
        self.visible = []
        self.filters = {}
        self._text = {}

    def append(self, rows, *, refilter=True):
        if rows:
            self.rows = sorted(self.rows + rows, key=lambda r: r["ts"])[-self.capacity:]
            if len(self._text) > self.capacity:
                self._text = {id(r): self._text[id(r)] for r in self.rows if id(r) in self._text}
            if refilter:
                self.filter(self.filters)

    def _search(self, row):
        key = id(row)
        # Retain the matching object, so an evicted row's id cannot be reused.
        if key not in self._text:
            self._text[key] = (row, json.dumps(row, ensure_ascii=False).casefold())
        return self._text[key][1]

    def filter(self, filters):
        self.beginResetModel()
        self.filters = dict(filters)
        level = getattr(logging, filters.get("level") or "DEBUG")
        term = filters.get("q", "").casefold()
        fields = [(k, filters[k].casefold()) for k in ("robot_id", "incident") if filters.get(k)]
        self.visible = [r for r in self.rows if getattr(logging, r["level"], 0) >= level
                        and (not filters.get("source") or source_for(r) == filters["source"])
                        and (not fields or all(v in str(r.get(k, "")).casefold() for k, v in fields))
                        and (not term or term in self._search(r))
                        and r["ts"] >= filters.get("after", "")]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return COLUMNS[section][0]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.visible[index.row()]
        key = COLUMNS[index.column()][1]
        if role == Qt.ItemDataRole.DisplayRole:
            if key == "source":
                return SOURCES.get(source_for(row), source_for(row))
            if key == "message" and row.get("exc_message"):
                return row["exc_message"]
            return str(row.get(key, ""))
        if role == Qt.ItemDataRole.ForegroundRole:
            return {"WARNING": QColor("#995000"), "ERROR": QColor("#ad171e"),
                    "CRITICAL": QColor("#ad171e")}.get(row["level"])


class StationReader(Reader):
    def __init__(self, url, token_file):
        super().__init__(url)
        self.token_file = Path(token_file)
        self.buffer = deque(maxlen=5000)
        self.mutex = threading.Lock()
        self.throttle = ErrorThrottle()

    def take(self):
        with self.mutex:
            rows = list(self.buffer)
            self.buffer.clear()
            return rows

    def run(self):
        last = 0
        while not self.isInterruptionRequested():
            try:
                token = self.token_file.read_text().strip()
                registry.add(token)
                with connect(self.url, open_timeout=2, close_timeout=0.2, proxy=None) as ws:
                    self.socket = ws
                    ws.send(json.dumps({"token": token, "since": last}))
                    while not self.isInterruptionRequested():
                        try:
                            row = json.loads(ws.recv(timeout=0.4))
                        except TimeoutError:
                            continue
                        last = row["seq"]
                        with self.mutex:
                            self.buffer.append(row)
            except Exception as exc:
                if not self.isInterruptionRequested():
                    count = self.throttle.allow("station_logs", type(exc))
                    if count is not None:
                        logging.getLogger("rp1.desktop").warning("desktop.station_logs_failed", exc_info=True,
                            extra={"incident": new_incident(), "suppressed": count})
                    self.msleep(900)
            finally:
                self.socket = None


class _ExportResult(QObject):
    finished = Signal(str)


class _ExportJob(QRunnable):
    def __init__(self, path, directories, snapshot):
        super().__init__()
        self.result = _ExportResult()
        self.args = (path, directories, snapshot)

    def run(self):
        try:
            export_bundle(*self.args)
        except Exception:
            incident = new_incident()
            logging.getLogger("rp1.desktop").exception("desktop.export_logs_failed", extra={"incident": incident})
            self.result.finished.emit(f"导出失败，请检查文件名和目录权限（诊断编号 {incident}）")
        else:
            self.result.finished.emit("诊断包已保存。")


class DesktopLogs(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window, self.reader, self.seq = window, None, 0
        self.model = LogModel()
        self.filters = {}
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        self.recent = QPushButton()
        self.recent.setCheckable(True)
        self.recent.clicked.connect(self.apply_filters)
        row.addWidget(self.recent)
        self.pause = QCheckBox("暂停滚动")
        row.addWidget(self.pause)
        export = QPushButton("导出诊断包")
        self.export_button = export
        self._export_job = None
        self.filter_timer = QTimer(self)
        self.filter_timer.setSingleShot(True)
        self.filter_timer.timeout.connect(self.apply_filters)
        export.clicked.connect(self.export)
        row.addWidget(export)
        layout.addLayout(row)
        bar = QHBoxLayout()
        for key, options in (("level", {"": "所有级别", **{s: s for s in ("INFO","WARNING","ERROR")}}),
                             ("source", {"": "所有来源", **SOURCES})):
            widget = QComboBox()
            for value, title in options.items():
                widget.addItem(title, value)
            self.filters[key] = widget
            widget.currentIndexChanged.connect(self.apply_filters)
            bar.addWidget(widget)
        for key, title in (("robot_id","机器人"), ("q","关键字"), ("incident","诊断编号")):
            widget = QLineEdit()
            widget.setPlaceholderText(title)
            widget.textChanged.connect(lambda _text: self.filter_timer.start(150))
            self.filters[key] = widget
            bar.addWidget(widget)
        layout.addLayout(bar)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.clicked.connect(self.inspect)
        layout.addWidget(self.table)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        layout.addWidget(self.detail)
        copy = QPushButton("复制详情")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.detail.toPlainText()))
        layout.addWidget(copy)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(500)
        self.recent.setText("最近 10 分钟 ERROR 0 条")

    def apply_filters(self, *_):
        values = {k: v.currentData() if isinstance(v, QComboBox) else v.text()
                  for k, v in self.filters.items()}
        if self.recent.isChecked():
            values.update(level="ERROR", after=self.cutoff())
        self.model.filter(values)

    @staticmethod
    def cutoff():
        return datetime.fromtimestamp(time.time()-600, timezone.utc).isoformat()

    def inspect(self, index):
        self.detail.setPlainText(json.dumps(self.model.visible[index.row()], ensure_ascii=False, indent=2))

    def tick(self):
        if not self.isVisible():
            return
        station = urlsplit(self.window.station_url)
        if self.reader is None and station.hostname == "127.0.0.1" and self.window.station_token_file:
            self.reader = StationReader(f"ws://127.0.0.1:{station.port}/api/v1/station/logs/stream",
                                        self.window.station_token_file)
            self.reader.start()
        rows = hub.since(self.seq, limit=5000)
        if rows:
            self.seq = rows[-1]["seq"]
        if self.reader:
            rows.extend(self.reader.take())
        self.model.append(rows, refilter=not self.recent.isChecked())
        if self.recent.isChecked():
            self.apply_filters()
        cutoff = self.cutoff()
        count = sum(r["level"] in ("ERROR", "CRITICAL") and r["ts"] >= cutoff for r in self.model.rows)
        self.recent.setText(f"最近 10 分钟 ERROR {count} 条")
        if rows and not self.pause.isChecked():
            self.table.scrollToBottom()

    def shutdown(self):
        self.timer.stop()
        if self.reader:
            self.reader.stop()
            self.reader = None

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出诊断包", "RP1-诊断.zip", "ZIP (*.zip)")
        if not path:
            return
        args = getattr(self.window, "_desktop_args", None)
        directory = Path(getattr(args, "station_dir", None) or "runtime/station")
        upload = (self.window.last_frame or {}).get("upload", {})
        status = {"station": {"robots": sorted(self.window.station_connections)},
                  "relay": {k: upload[k] for k in ("pending_windows","pending_bytes","review_windows")
                            if k in upload},
                  "platform_tasks": [t.get("status") for t in getattr(self.window,"_tasks", [])]}
        if self._export_job is None:
            self.export_button.setEnabled(False)
            self.detail.setPlainText("正在后台生成脱敏诊断包…")
            self._export_job = _ExportJob(path, [directory / "logs", directory.parent / "logs"], status)
            self._export_job.result.finished.connect(self._export_done, Qt.ConnectionType.QueuedConnection)
            QThreadPool.globalInstance().start(self._export_job)

    def _export_done(self, message):
        self._export_job = None
        self.export_button.setEnabled(True)
        self.detail.setPlainText(message)
