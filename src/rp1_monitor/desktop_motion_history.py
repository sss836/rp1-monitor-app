"""Factory motion history, independent from active recording controls and uploads."""

from copy import deepcopy
from datetime import datetime
from threading import Event

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QThread, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import ledger_progress
from . import motion_history as mh
from .factory_client import FactoryClient
from .factory_duration_policy import duration_requirement

TYPES = {"standing": "站立", "walking": "行走", "running": "跑步", "stunt": "UFO特技"}
STATES = {"sealed": "已结束", "interrupted": "已中断", "fault": "记录故障"}


def clock(stamp):
    if not stamp:
        return "—"
    try:
        return (
            datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
        )
    except (ValueError, AttributeError):
        return "时间待核对"


def elapsed(seconds):
    if seconds is None:
        return "—"
    h, r = divmod(int(seconds), 3600)
    return f"{h:02d}:{r // 60:02d}:{r % 60:02d}"


def duration(item):
    if item.duration is not None:
        return elapsed(item.duration)
    m = item.manifest
    wall = (
        datetime.fromisoformat(m["ended_at"].replace("Z", "+00:00"))
        - datetime.fromisoformat(m["started_at"].replace("Z", "+00:00"))
    ).total_seconds()
    return "约 " + elapsed(wall) if wall >= 0 else "—"


def text(label=""):
    result = QLabel(label)
    result.setTextFormat(Qt.TextFormat.PlainText)
    result.setWordWrap(True)
    result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return result


class HistoryJob(QThread):
    update = Signal(object)
    notice = Signal(str)

    def __init__(self, store, sn, target, provider, session, manual, selected, previous):
        super().__init__()
        self.store = store
        self.sn = sn
        self.target = target
        self.provider = provider
        self.session = session
        self.manual = manual
        self.selected = selected
        self.cancel = Event()
        self.reader = None
        self.result = None
        self.error = ""
        self.previous = previous
        self.refreshed = False

    def stop(self):
        self.cancel.set()
        if self.reader:
            self.reader.cancel_current_request()

    def open_reader(self):
        self.reader = self.provider(self.session["generation"], self.cancel)
        return self.reader

    def run(self):
        try:
            issue = "平台未登录"
            get_reader = None
            if self.store.free_test or self.store.sn_domain(self.sn)["system"] != "MFG":
                issue = "仅本机与机器人，当前不是量产样品"
            elif self.session.get("authenticated"):
                if self.session.get("system") != "MFG" or not self.session.get(
                    "can_submit_factory"
                ):
                    issue = "平台无权限，需量产执行员或管理员"
                elif not self.provider:
                    issue = "平台接口不支持恢复"
                else:
                    get_reader = self.open_reader
            robot, robot_issue = None, "机器人未连接"
            if self.target:
                try:
                    robot = FactoryClient(self.target[0])
                except ValueError as exc:
                    robot_issue = mh.diagnostic("机器人", exc)
            with ledger_progress.track(lambda msg, _: self.notice.emit(msg), self.cancel.is_set):
                self.result = mh.refresh(
                    self.store,
                    self.sn,
                    robot=robot,
                    target=self.target[1:3] if robot else None,
                    robot_issue=robot_issue,
                    get_reader=get_reader,
                    previous=self.previous,
                    platform_issue=issue,
                    sync=self.manual,
                    selected=self.selected,
                    cancelled=self.cancel.is_set,
                    show=lambda data: self.update.emit(deepcopy(data)),
                )
        except Exception as exc:
            self.error = mh.diagnostic("历史记录", exc)
        finally:
            if self.reader:
                self.reader.clear()


class MotionHistory(QObject):
    def __init__(self, host, table):
        super().__init__(host)
        self.host = host
        self.session = {}
        self.provider = None
        self.task = None
        self.retiring = set()
        self.painted_kind = None
        self.scope = None
        self.key = None
        self.data = None
        self.pending = None
        self.rows = []
        self.message = ""
        self.widget = QWidget()
        self.widget.setObjectName("factoryMotionCard")
        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self.result = QWidget()
        self.result.setObjectName("factoryMotionMetrics")
        self.grid = QGridLayout(self.result)
        self.grid.setContentsMargins(12, 8, 12, 8)
        self.grid.setHorizontalSpacing(18)
        self.fields = []
        title = text("历史测试结果")
        title.setObjectName("factoryMotionHeading")
        self.grid.addWidget(title, 0, 0)
        for i in range(8):
            label = text()
            self.grid.addWidget(label, i // 3 + 1, i % 3, 1, 2 if i == 7 else 1)
            self.fields.append(label)
        for col in range(3):
            self.grid.setColumnStretch(col, 1)
        layout.addWidget(self.result)
        header = QHBoxLayout()
        title = text("历史片段")
        title.setObjectName("factoryMotionHeading")
        header.addWidget(title)
        self.counts = text("请先打开 SN")
        self.counts.setObjectName("factoryMotionCaption")
        header.addWidget(self.counts, 1)
        self.sync = QPushButton("同步历史记录")
        self.sync.setToolTip(
            "核对当前 SN 的全部运控类型，仅补读和恢复缺少的本机原件，不上传数据或提交报告。"
        )
        self.sync.clicked.connect(lambda: self.start(True))
        header.addWidget(self.sync)
        layout.addLayout(header)
        self.table = table
        table.setAccessibleName("运控历史片段")
        table.setMinimumHeight(116)
        table.setMaximumHeight(203)
        table.verticalHeader().hide()
        head = table.horizontalHeader()
        head.setStretchLastSection(False)
        head.setMinimumSectionSize(48)
        head.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        for col in (0, 2, 3, 4, 8):
            head.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        table.cellDoubleClicked.connect(self.details_at)
        layout.addWidget(table)
        self.status = text()
        self.status.setObjectName("factoryMotionCaption")
        layout.addWidget(self.status)
        self.result.hide()

    def bind(self, service, session):
        incoming = {
            k: session.get(k)
            for k in ("generation", "authenticated", "system", "can_submit_factory")
        }
        incoming["user_id"] = (session.get("user") or {}).get("id")
        reader = getattr(service, "motion_reader", None)
        if incoming != self.session or reader != self.provider:
            if reader != self.provider:
                self.scope = None
            self.provider = reader
            self.session = incoming
            self.check()

    def target(self):
        host = self.host
        return None if host._motion_paused else host._motion_target()

    def current(self):
        host = self.host
        return host.sn, host.model.currentData(), self.session, self.target()

    def invalidate(self):
        self.key = None
        self.check()

    def check(self):
        host = self.host
        if host.closing:
            return
        scope = self.current()
        if self.scope != scope:
            if self.task:
                self.task.stop()
                # Do not wait on a different SN to show this SN's local list.
                # Bound the number of old requests and serialize each sample's cache.
                if self.task.sn != host.sn and not self.retiring:
                    self.retiring.add(self.task)
                    self.task = None
            self.scope = scope
            self.key = self.pending = self.data = None
            self.message = ""
            self.render()
        waiting = any(t.sn == host.sn for t in self.retiring)
        self.sync.setEnabled(bool(host.sn) and not waiting and not (self.task and self.task.manual))
        if not host.sn or waiting:
            return
        kind = host.test_type.currentData()
        if self.task:
            if self.painted_kind != kind:
                self.render()
            return
        fingerprint = (
            kind,
            tuple(sorted((r["segment_id"], r["sha256"]) for r in host.local_rows)),
            tuple(
                (r["segment_id"], r["state"], r["ended_at"])
                for r in host.remote_rows
                if r["sn"] == host.sn and r["state"] != "recording"
            ),
        )
        if self.key != fingerprint:
            if self.key and self.key[0] != kind:
                self.message = ""
            self.key = fingerprint
            if (
                not host.local_rows
                and not self.target()
                and not self.session.get("authenticated")
                and not self._has_packages()
            ):
                self.data = mh.History(
                    host.sn, None, issues={"robot": "机器人未连接", "platform": "平台未登录"}
                )
                self.render()
                return
            self.render()
            self.start()

    def _has_packages(self):
        import os

        try:
            with os.scandir(self.host.store.packages) as entries:
                return next(entries, None) is not None
        except OSError:
            return True  # report the storage issue through the background reader

    def start(self, manual=False, selected=None):
        host = self.host
        if not host.sn or host.closing or any(t.sn == host.sn for t in self.retiring):
            return
        if self.task:
            if manual and not self.task.manual:
                self.pending = (True, selected)
                self.task.stop()
                self.status.setText("正在切换到原件同步…")
            return
        self.task = HistoryJob(
            host.store,
            host.sn,
            self.target(),
            self.provider,
            self.session,
            manual,
            selected,
            self.data,
        )
        self.task.update.connect(self.receive)
        self.task.notice.connect(self.progress)
        self.task.finished.connect(self.finished)
        self.sync.setEnabled(not manual)
        self.status.setText("正在核对本机片段索引…")
        self.task.start()

    def valid(self):
        return (
            not self.host.closing
            and self.task
            and not self.task.cancel.is_set()
            and self.scope == self.current()
        )

    @Slot(object)
    def receive(self, value):
        if self.sender() is self.task and self.valid():
            self.data = value
            if value.reindexed and not self.task.refreshed:
                self.task.refreshed = True
                self.host.refresh_local()
            self.render()

    @Slot(str)
    def progress(self, value):
        if self.sender() is self.task and self.valid():
            self.status.setText(value)

    @Slot()
    def finished(self):
        task = self.sender()
        if task in self.retiring:
            self.retiring.remove(task)
            task.deleteLater()
            self.check()
            return
        if task is not self.task:
            return
        ok = self.valid()
        self.task = None
        task.deleteLater()
        if self.host.closing:
            return
        if ok:
            if task.error:
                self.status.setText(task.error)
                self.status.setStyleSheet("color:#96510b")
            else:
                self.data = task.result
                if task.manual:
                    h = self.data
                    title = (
                        "同步完成" if not h.failed and not h.issues else "同步结束，部分来源待核对"
                    )
                    self.message = (
                        f"{title} · 当前 SN 共发现 {len(h.items)} 段，原有 {h.before} 段，"
                        f"从机器人补读 {h.restored['robot']} 段，从平台恢复 {h.restored['platform']} 段，失败 {len(h.failed)} 段。"
                    )
                    if h.failed:
                        self.message += "\n" + "\n".join(h.failed)
                h = self.data
                if h.reindexed or any(h.restored.values()):
                    if self.key:
                        self.key = (
                            self.key[0],
                            tuple(
                                sorted(
                                    (s.uid, s.manifest["sha256"])
                                    for s in h.items.values()
                                    if s.local
                                )
                            ),
                            self.key[2],
                        )
                    if not task.refreshed or any(h.restored.values()):
                        self.host.refresh_local()
                self.render()
        if self.pending and self.scope == self.current():
            args, self.pending = self.pending, None
            self.start(*args)
        else:
            self.check()

    def shutdown(self):
        if self.task:
            self.task.stop()
            return False
        return not self.retiring

    def render(self):
        kind = self.host.test_type.currentData()
        self.painted_kind = kind
        h = self.data
        self.render_result()
        if not h:
            self.table.setRowCount(0)
            self.rows = []
            self.counts.setText("正在读取本机记录…" if self.host.sn else "请先打开 SN")
            self.status.clear()
            return
        rows = h.visible(kind)
        self.rows = rows
        local = sum(s.local for s in rows)

        def count(key, name, verb):
            if key in h.issues:
                return name + (" 查询中" if "查询中" in h.issues[key] else " 未知")
            return f"{name}{verb} {sum(key in s.copies for s in rows)} 段"

        self.counts.setText(
            f"历史记录 {len(rows)} 段  ｜  本机已有 {local} 段  ｜  "
            f"{count('robot', '机器人', '已有')}  ｜  {count('platform', '平台', '已备份')}"
        )
        notes = list(h.issues.values())
        if h.reindexed:
            notes.append(f"已核验并补建 {h.reindexed} 段本机原件索引")
        if h.review_issue and kind == "standing":
            notes.append(h.review_issue)
        if h.platform_count is not None and not any("platform" in s.copies for s in rows):
            notes.append("平台未备份此类型的原件")
        if "platform" in h.issues and "查询中" not in h.issues["platform"]:
            notes.append("平台状态未知")
        if h.stale:
            notes.append("保留上次查询的片段，待重新核对后可恢复")
        if h.conflicts():
            notes.append("片段 ID 相同但内容不一致，冲突副本已保留，不会覆盖")
        if not rows:
            notes.insert(0, "当前尚未找到匹配的原始记录，结论摘要不含原始采样")
        if self.message:
            notes.insert(0, self.message)
        if any(s.local_missing for s in rows):
            notes.append("本机索引存在但文件缺失，请同步历史记录")
        if any(s.local_problem for s in rows):
            notes.extend(dict.fromkeys(s.local_problem for s in rows if s.local_problem))
        self.status.setText(" · ".join(notes))
        self.status.setStyleSheet(
            "color:#895307" if h.failed or h.conflicts() or h.issues else "color:#416284"
        )
        current = self.table.currentRow()
        prior = self.table.item(current, 0) if current >= 0 else None
        uid = prior.data(Qt.ItemDataRole.UserRole) if prior else None
        self.table.setRowCount(0)
        self.table.setRowCount(len(rows))
        for i, item in enumerate(rows):
            m = item.manifest
            name = TYPES[kind] + (" · 模拟" if m["source_kind"] == "simulated" else "")
            valid = m["valid_counts"]
            state = (
                "上次查询"
                if item.uid in h.stale
                else "文件缺失"
                if item.local_missing
                else "内容冲突"
                if item.conflicts
                else "校验失败"
                if item.local_problem
                else STATES[m["state"]]
            )

            def mark(key, current=item):
                if key in current.conflicts:
                    return "冲突"
                if key == "local" and current.local_problem:
                    return "异常"
                if key == "local" and current.local_missing:
                    return "缺失"
                if key in h.issues:
                    return "未知"
                return "有" if key in current.copies else "无"

            self.host._fill(
                self.table,
                i,
                [
                    clock(m["started_at"]),
                    name,
                    duration(item),
                    valid["motion"],
                    valid["health"],
                    mark("local"),
                    mark("robot"),
                    mark("platform"),
                    state,
                ],
            )
            self.table.item(i, 0).setData(Qt.ItemDataRole.UserRole, item.uid)
            tip = f"{m['sn']}  ·  {m['robot_id']}  ·  {m['source_kind']}\n{item.uid}\nSHA256  {m['sha256']}"
            for col in range(9):
                cell = self.table.item(i, col)
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                cell.setToolTip(item.local_problem or tip)
                if cell.text() in {"内容冲突", "冲突", "异常", "校验失败", "文件缺失", "缺失"}:
                    cell.setForeground(QColor("#b33b46"))
                elif cell.text() == "有":
                    cell.setForeground(QColor("#137752"))
            if item.uid == uid:
                self.table.selectRow(i)
            self.table.setCellWidget(i, 9, self.menu(item))
        self.table.resizeRowsToContents()

    def render_result(self):
        host = self.host
        if (
            not self.data
            or host.test_type.currentData() != "standing"
            or not hasattr(host, "workbench")
        ):
            self.result.hide()
            return
        panel = host.workbench
        row = next(
            (r for r in panel._rows if r.get("row_key") == "SYS-009" and panel._rows_sn == host.sn),
            None,
        )
        try:
            result = mh.standing_evidence(host.store, host.sn, row, self.data)
        except Exception as exc:
            self.status.setText(mh.diagnostic("站立复核", exc))
            result = None
        self.result.setVisible(bool(result))
        if not result:
            return
        linked = result["linked"]
        times = []
        ids = []
        for s in linked:
            seconds = s.duration
            verdict = (
                "时长未知"
                if seconds is None
                else (
                    "满足"
                    if duration_requirement("standing", seconds)["duration_satisfied"]
                    else "不足"
                )
            )
            times.append(f"{s.uid[:8]}  {elapsed(seconds)}（{verdict}）")
            ids.append(s.uid[:8])
        origin = result["origin"]
        if not linked and result["verdict"] != "未测试":
            origin += " · 无已核验关联原件"
        fields = [
            "最终结论　" + result["verdict"],
            "结论来源　" + origin,
            "判定方式　" + result["decision"],
            "关联片段　" + ("、".join(ids) or "尚未核对"),
            "实际记录时长 / 7200 秒　" + ("\n".join(times) or "无法核对"),
            "人工复核人　" + (result["reviewer"] or "未记录"),
            "测试时间　" + clock(result["started"]) + " 至 " + clock(result["ended"]),
            "人工复核理由　" + (result["reason"] or "未记录"),
        ]
        for label, value in zip(self.fields, fields):
            label.setText(value)
        self.fields[3].setToolTip("\n".join(s.uid for s in linked))
        self.fields[4].setToolTip(
            "\n".join(f"{s.uid} · {s.duration} 秒" for s in linked if s.duration is not None)
        )

    def menu(self, item):
        button = QToolButton()
        button.setText("操作")
        button.setAccessibleName("片段操作 " + item.uid)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(button)
        for name, action in [
            ("查看详情", "details"),
            ("查看曲线", "curve"),
            ("查看关键统计", "stats"),
            ("从机器人补读", "robot"),
            ("从平台恢复", "platform"),
            ("导出数据", "export"),
        ]:
            entry = menu.addAction(name)
            enabled = item.local
            if action in ("robot", "platform"):
                enabled = (
                    not item.local
                    and not item.local_problem
                    and not item.conflicts
                    and action in item.copies
                    and action not in self.data.issues
                )
            entry.setEnabled(action == "details" or enabled)
            entry.triggered.connect(lambda _, op=action, s=item: self.act(s, op))
        button.setMenu(menu)
        return button

    @Slot(int, int)
    def details_at(self, i, _column):
        if 0 <= i < len(self.rows):
            self.act(self.rows[i], "details")

    def act(self, item, action):
        host = self.host
        if (
            host.closing
            or self.scope != self.current()
            or not self.data
            or self.data.items.get(item.uid) is not item
            or item not in self.rows
        ):
            return
        m = item.manifest
        if action == "details":
            values = [
                f"{m['sn']} · {m['robot_id']} · {m['source_kind']} · {TYPES[m['test_type']]}",
                f"片段 ID　{item.uid}",
                f"记录时间　{clock(m['started_at'])} 至 {clock(m['ended_at'])}",
                f"记录时长　{duration(item)}　{STATES[m['state']]}",
                "运控有效点　{motion}　健康有效点　{health}".format(**m["valid_counts"]),
                f"事件数　{m['event_count']}　原件字节数　{m['bytes']}",
                f"SHA256　{m['sha256']}",
            ]
            if item.duration is None:
                values.append("约值来自起止时间，原始采集时长须取回原件核对。")
            if item.local_problem:
                values.append(item.local_problem)
            if item.conflicts:
                values.append("同 ID 不同内容，显示优先副本信息，禁止自动覆盖。")
            box = QMessageBox(host)
            box.setWindowTitle("运控片段详情")
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText("\n".join(values))
            box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            box.exec()
        elif action in {"robot", "platform"}:
            self.start(True, (item.uid, m["sha256"], action))
        elif item.local and not host.busy and not host.result_summary.busy:
            if action == "export":
                path, _ = QFileDialog.getSaveFileName(
                    host, "导出原件、清单和采样 CSV", item.uid + ".zip", "ZIP (*.zip)"
                )
                if path:
                    host._job(
                        lambda: mh.export_segment(host.store, m, path),
                        lambda p: self.status.setText(f"已导出 {p}"),
                    )
            else:
                index = next(
                    (
                        i
                        for i, row in enumerate(host.local_rows)
                        if row["segment_id"] == item.uid and row["sha256"] == m["sha256"]
                    ),
                    None,
                )
                if index is None:
                    self.status.setText("本机索引已变化，请重新同步历史记录。")
                    return
                if hasattr(host, "more_data"):
                    host.more_data.setChecked(True)
                host.work_tabs.setCurrentIndex(1)
                with QSignalBlocker(host.local_table):
                    host.local_table.selectRow(index)
                host.select_local(draw_curve=action == "curve", expected=m)
        else:
            self.status.setText("请等待本机操作完成后重试，或先取回该片段原件。")
