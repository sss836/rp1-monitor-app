"""Operator view for the optional 28-axis interactive head."""
import logging
import sqlite3
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMenu,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import head_check_io, head_gamepad, head_gamepad_io, head_network, head_sync, head_versions
from . import interactive_head as records
from .desktop_factory import _table
from .desktop_factory_workbench import _label
from .desktop_head_gamepad import GamepadDialog
from .desktop_head_mirror import MirrorControls
from .factory_test_catalog import HEAD_CASE_CODE
from .head_checks import AV_NAMES, assess_av
from .logging_setup import new_incident

LINK_KEYS = ("robot_id", "relay_url", "generation", "station_url", "station_token_file", "tunnel")


def _time(value):
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _button(title, action, *, primary=False):
    button = QPushButton(title)
    button.setObjectName("workbenchPrimary" if primary else "workbenchQuiet")
    button.clicked.connect(action)
    return button


class HeadChecksPage(QWidget):
    def __init__(self, workbench):
        super().__init__()
        self.workbench, self.host = workbench, workbench.host
        self.snapshot = None
        self.gamepad_dialog = None
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        self.last = {"network": _label("", "workbenchSection")}
        self.address = QLineEdit(head_versions.HEAD_IP)
        self.address.setAccessibleName("交互头有线或无线 IPv4 地址")
        self.address.setMaximumWidth(180)
        self.address.setMaxLength(64)
        self.mirror_controls = MirrorControls(self.host.head_mirror, self.address)
        self.address.textEdited.connect(self.host.head_mirror.stop)
        connection = QHBoxLayout()
        connection.addWidget(_label("头板 IP"))
        connection.addWidget(self.address)
        connection.addWidget(self.mirror_controls, 1)
        body.addLayout(connection)
        bar = QHBoxLayout()
        bar.addWidget(_label("头部音视频", "workbenchSection"))
        self.last["quick"] = _label()
        bar.addWidget(self.last["quick"])
        self.av_status = _label("", "workbenchHelp")
        bar.addWidget(self.av_status, 1)
        self.quick_button = _button("一键运行头部功能快检", lambda: self.run_check("av"), primary=True)
        self.quick_button.setToolTip("仅测试屏幕、摄像头、扬声器及麦克风。退出头板工具箱后再点，测试期间部分头板服务会暂停。")
        bar.addWidget(self.quick_button)
        body.addLayout(bar)
        self.av_help = _label("先退出头板工具箱。看实体屏幕 7 种图案和相机预览，听语音，看到「请讲话」时说话并听回放。全程不动电机。", "workbenchHelp")
        body.addWidget(self.av_help)
        results = QGridLayout()
        self.av_labels = {}
        for col, name in enumerate(AV_NAMES):
            self.av_labels[name] = _label()
            results.addWidget(self.av_labels[name], 0, col)
            results.setColumnStretch(col, 1)
        body.addLayout(results)
        self.confirm_panel = QWidget()
        confirm = QHBoxLayout(self.confirm_panel)
        confirm.setContentsMargins(0, 0, 0, 0)
        confirm.addWidget(_label("画面和声音正常吗？", "workbenchSection"))
        self.av_note = QLineEdit()
        self.av_note.setMaxLength(500)
        self.av_note.setPlaceholderText("可选填异常项或备注")
        confirm.addWidget(self.av_note, 1)
        self.confirm_good = _button("全部正常", lambda: self.confirm_av("pass"), primary=True)
        self.confirm_bad = _button("存在异常", lambda: self.confirm_av("fail"))
        confirm.addWidget(self.confirm_good)
        confirm.addWidget(self.confirm_bad)
        self.confirm_panel.hide()
        body.addWidget(self.confirm_panel)
        self.feedback = _label("", "workbenchHelp")
        body.addWidget(self.feedback)
        bar = QHBoxLayout()
        self.network_progress = _label()
        bar.addWidget(_label("三板互通", "workbenchSection"))
        bar.addWidget(self.last["network"])
        bar.addWidget(self.network_progress, 1)
        self.network_button = _button("一键测试三板互通", lambda: self.run_check("network"), primary=True)
        bar.addWidget(self.network_button)
        body.addLayout(bar)
        links = QGridLayout()
        links.setHorizontalSpacing(12)
        links.setVerticalSpacing(4)
        self.network_cells = {}
        for col, title in enumerate(("方向", "源 IP → 目标 IP", "收/发", "丢包率", "平均延时 (ms)", "结果")):
            links.addWidget(_label(title, "workbenchEyebrow"), 0, col)
        for row, (key, (_, _, src, dst)) in enumerate(head_network.ROUTES.items(), 1):
            links.addWidget(_label(head_network.direction(key)), row, 0)
            links.addWidget(_label(f"{src} → {dst}"), row, 1)
            self.network_cells[key] = [_label() for _ in range(4)]
            for col, cell in enumerate(self.network_cells[key], 2):
                links.addWidget(cell, row, col)
        for column, weight in enumerate((3, 7, 2, 2, 3, 2)):
            links.setColumnStretch(column, weight)
        body.addLayout(links)
        self.network_note = _label("", "workbenchHelp")
        body.addWidget(self.network_note)
        self._show_network()
        body.addSpacing(4)
        pad_bar = QHBoxLayout()
        pad_bar.addWidget(_label("手柄穿透", "workbenchSection"))
        self.last["gamepad"] = _label("", "workbenchSection")
        pad_bar.addWidget(self.last["gamepad"])
        self.pad_progress = _label()
        pad_bar.addWidget(self.pad_progress, 1)
        self.pad_details = _button("查看明细", self.show_gamepad)
        self.pad_advanced = QPushButton("高级选项")
        self.pad_advanced.setObjectName("workbenchQuiet")
        menu = QMenu(self.pad_advanced)
        self.full_gamepad_action = menu.addAction("完整手柄映射测试（27 项）")
        self.full_gamepad_action.triggered.connect(lambda: self.run_check("gamepad", quick=False))
        self.pad_advanced.setMenu(menu)
        self.gamepad_button = _button("一键测试手柄穿透", lambda: self.run_check("gamepad"), primary=True)
        pad_bar.addWidget(self.pad_details)
        pad_bar.addWidget(self.pad_advanced)
        pad_bar.addWidget(self.gamepad_button)
        body.addLayout(pad_bar)
        body.addWidget(_label("接收器插在 NX。退出推理和运控，固定机身并断开电机动力后，再操作手柄。", "workbenchHelp"))
        body.addSpacing(4)
        version_bar = QHBoxLayout()
        version_bar.addWidget(_label("三板软件版本", "workbenchSection"))
        self.capture_label = _label("", "workbenchEyebrow")
        version_bar.addWidget(self.capture_label, 1)
        self.read_button = _button("仅读取版本", lambda: self.run_check("versions"))
        self.read_button.setToolTip("读取并保存软件版本，不重新测试网络。版本变化或未读全时另存一组。")
        version_bar.addWidget(self.read_button)
        body.addLayout(version_bar)
        self.version_labels = {}
        versions = QGridLayout()
        versions.setHorizontalSpacing(16)
        for row, (board, name) in enumerate(head_versions.NAMES.items()):
            versions.addWidget(_label(name, "workbenchSection"), row, 0)
            versions.addWidget(_label(head_versions.PACKAGES[board][0]), row, 1)
            major, extra = _label("", "workbenchSection"), _label("", "workbenchHelp")
            self.version_labels[board] = (major, extra)
            versions.addWidget(major, row, 2)
            versions.addWidget(extra, row, 3)
        versions.setColumnStretch(3, 1)
        body.addLayout(versions)
        body.addSpacing(4)
        self.version_note = _label("", "workbenchHelp")
        body.addWidget(self.version_note)
        axes = QHBoxLayout()
        axes.addWidget(_label("双轴单独登记", "workbenchSection"))
        self.choices = {}
        for key in ("yaw", "pitch"):
            name = records.CHECKS[key][0]
            axes.addWidget(_label(name))
            self.last[key] = _label()
            axes.addWidget(self.last[key])
            choice = QComboBox()
            choice.setAccessibleName(name + "现场测试结果")
            choice.addItem("不修改", None)
            for code in ("pass", "fail"):
                choice.addItem(records.RESULTS[code], code)
            axes.addWidget(choice)
            self.choices[key] = choice
        axes.addStretch()
        body.addLayout(axes)
        body.addWidget(_label("仅登记现场已完成的双轴测试。逐轴核对运动平顺、回中、失能，未测的轴保留「不修改」。", "workbenchHelp"))
        bottom = QHBoxLayout()
        self.note = QLineEdit()
        self.note.setAccessibleName("现场测试备注")
        self.note.setPlaceholderText("双轴测试备注（可选）")
        self.note.setMaxLength(500)
        bottom.addWidget(self.note, 1)
        self.history_button = _button("本轮历史", self.history)
        self.archive_label = _label("", "workbenchHelp")
        self.archive_label.setToolTip("当前 SN 的全部交互头联调记录，核对主控回执后显示已确认。")
        bottom.addWidget(self.archive_label)
        bottom.addWidget(self.history_button)
        self.save_button = _button("保存双轴结果", self.save, primary=True)
        bottom.addWidget(self.save_button)
        body.addLayout(bottom)
        body.addStretch(1)

    def clear(self):
        self.snapshot = None
        self.address.setText(head_versions.HEAD_IP)
        self.feedback.clear()
        self.archive_label.clear()
        self.pad_progress.clear()
        self.pad_details.setEnabled(False)
        self.capture_label.clear()
        self.version_note.clear()
        self.av_note.clear()
        self.confirm_panel.hide()
        self.av_status.clear()
        for label in self.av_labels.values():
            label.clear()
            label.setToolTip("")
        for major, extra in self.version_labels.values():
            major.clear()
            extra.clear()
        for label in self.last.values():
            label.clear()
            label.setToolTip("")
        self._show_network()
        self._reset_form()

    def _show_network(self, current=None, *, running=False):
        links = current.get("pings", {}) if current else {}
        pending = "测试中" if running else "未测试"
        self.last["network"].setText(records.RESULTS[current["result"]] if current else pending)
        self.network_progress.setText(f"{head_network.passed(links)}/6 方向无丢包" if links else "每方向 4 包")
        notes = []
        if current:
            notes.append("测试时间 " + _time(current["at"]) if links else current["note"])
        for key, cells in self.network_cells.items():
            row = links.get(key)
            state = head_network.status(row) if row else None
            values = (*head_network.readings(row), head_network.LABELS.get(state, pending))
            for cell, text in zip(cells, values):
                cell.setText(text)
                cell.setToolTip(head_network.describe(row) if row else "")
            cells[-1].setStyleSheet({"pass": "color:#20815b", "fail": "color:#b33b46",
                                     "incomplete": "color:#986923"}.get(state, ""))
            if row and row["error"] and row["error"] not in notes:
                notes.append(row["error"])
        self.network_note.setText(" · ".join(notes))
        self.network_note.setVisible(bool(notes))

    def _reset_form(self):
        for combo in self.choices.values():
            combo.setCurrentIndex(0)
        self.note.clear()

    def _failure(self, error):
        incident = new_incident()
        logging.getLogger("rp1.factory").error("head.records", extra={"incident": incident},
                                              exc_info=(type(error), error, error.__traceback__))
        reason = str(error) if type(error) is ValueError else "操作失败，请检查连接和本机记录"
        self.feedback.setText(f"{reason}（诊断编号 {incident}）")

    def refresh(self):
        sn = self.host.sn
        try:
            snap = records.current(self.host.store, sn)
            archive = head_sync.archive_status(self.host.store, sn)
        except (ValueError, TypeError, sqlite3.Error) as error:
            self.clear()
            self.setEnabled(False)
            self._failure(error)
            self._show_status("记录异常")
            return
        self.setEnabled(True)
        old = self.snapshot or {}
        capture = snap["capture"]
        if old.get("cycle_id") != snap["cycle_id"] or old.get("capture") != capture:
            self.clear()
            if capture:
                self.address.setText(capture["boards"]["head"]["address"])
        self.snapshot = snap
        self.archive_label.setText(archive)
        try:
            self.host.result_summary.show_head_summary(snap)
        except (ValueError, TypeError, sqlite3.Error) as error:
            self.host.result_summary.show_head_summary(None)
            self._failure(error)
        self._show_status(records.summary(snap))
        writable = not snap["closed"]
        self.quick_button.setEnabled(writable)
        self._show_av(snap["checks"].get("quick"), writable)
        self.read_button.setEnabled(writable)
        self.network_button.setEnabled(writable)
        self._show_network(snap["checks"].get("network"))
        self.gamepad_button.setEnabled(writable)
        self.pad_advanced.setEnabled(writable)
        self.full_gamepad_action.setEnabled(writable)
        current = snap["checks"].get("gamepad", {})
        self.pad_details.setEnabled("gamepad" in current)
        self.last["gamepad"].setText(records.RESULTS.get(current.get("result"), "未测试"))
        if pad := current.get("gamepad"):
            passed, _, total = head_gamepad.counts(pad)
            scope = "快检" if head_gamepad.is_quick(pad) else "完整映射"
            self.pad_progress.setText(f"{scope} {passed}/{total} · {_time(current['at'])}")
        else:
            self.pad_progress.setText(current.get("note", "按 A 松开，再推左摇杆并回中"))
        self.pad_progress.setToolTip(_time(current["at"]) if current else "")
        self.address.setEnabled(writable)
        self.history_button.setEnabled(bool(capture))
        self.history_button.setText(f"本轮历史（{len(snap['history'])}）")
        self.save_button.setEnabled(bool(capture) and writable)
        self.note.setEnabled(self.save_button.isEnabled())
        for board, (major, extra) in self.version_labels.items():
            row = capture["boards"][board] if capture else None
            primary, *others = head_versions.PACKAGES[board]
            versions = row["versions"] if row else {}
            major.setText(versions.get(primary, "未读到" if row else "未读取"))
            extra.setText(row["error"] if row and row["error"] else "　".join(
                name + " " + versions.get(name, "—") for name in others))
        requirements = []
        for _, package, expected, actual, state in records.comparison(snap):
            requirements.append(f"{package} {expected} " + ("✓" if state == "通过" else f"（实测 {actual or '未读到'}）"))
        self.version_note.setText("标准版本　" + "　".join(requirements))
        self.version_note.setStyleSheet("color:#b33b46" if capture and any(
            state != "通过" for *_, state in records.comparison(snap)) else "")
        self.capture_label.setText(
            (f"{capture['robot_id']} · {snap['cycle_id']} · 已保存 {_time(capture['observed_at'])}"
             if capture else "请先核对样品 SN 和三块板，再读取版本。") + (" · 本轮已关闭" if not writable else ""))
        for key, choice in self.choices.items():
            current = snap["checks"].get(key)
            choice.setEnabled(bool(capture) and writable)
            label = self.last[key]
            label.setText(records.RESULTS[current["result"]] if current else "未测试")
            colors = {"pass": "#20815b", "fail": "#b33b46", "av_only": "#986923"}
            color = colors.get(current["result"] if current else "", "#576c88")
            label.setStyleSheet(f"color:{color};font-weight:600;")
            label.setToolTip(f"{_time(current['at'])} · {current['capture_id'][:8]}\n{current['note']}" if current else "")

    def _show_av(self, row=None, writable=False, *, running=False):
        row = row or {}
        if not self.snapshot or row.get("capture_id") != getattr(self, "av_id", None):
            self.av_note.clear()
        self.av_id = row.get("capture_id")
        self.last["quick"].setText("进行中" if running else records.RESULTS.get(row.get("result"), "未测试"))
        self.av_status.setText("请观察头板并按提示讲话…" if running else row.get("note", ""))
        self.av_status.setToolTip(row.get("at", "") + "\n" + row.get("note", ""))
        items = assess_av(row["av"])[1] if "av" in row else {}
        for name, label in self.av_labels.items():
            state, message = items.get(name, ("", ""))
            label.setText(name + " · " + records.RESULTS.get(state, "检测中" if running else "未取得"))
            label.setToolTip(message)
        self.confirm_panel.setVisible(writable and row.get("result") == "pending" and "av" in row)

    def confirm_av(self, decision):
        if self.host.busy or self.host.closing or not self.snapshot:
            return
        try:
            capture = self.snapshot["capture"]
            robot = capture["robot_id"]
            self._guard(robot)
            if head_versions.head_ip(self.address.text()) != capture["boards"]["head"]["address"]:
                raise ValueError("头板 IP 已切换，请核对本次快检")
            context = self.host.motor_maintenance_context() or {}
            if context.get("connected") and context.get("robot_id") != robot:
                raise ValueError("当前实机与快检时不一致，未保存现场确认")
            records.save_results(self.host.store, self.host.sn, robot, self.snapshot["cycle_id"],
                                 self.av_id, {"av_observation": decision}, self.av_note.text())
        except (ValueError, sqlite3.Error) as error:
            self._failure(error)
            return
        self.av_note.clear()
        self.refresh()
        self.feedback.setText("已保存音视频现场确认 · " + records.RESULTS[decision])

    def _show_status(self, text):
        item = self.workbench.case_items[HEAD_CASE_CODE]
        item.setText(1, text.split(" · ")[0] if text.startswith("版本") else text)
        item.setToolTip(1, text)
        self.workbench.status_labels[HEAD_CASE_CODE].setText(text)
        self.host.head_button.setText("交互头联调 · " + item.text(1))

    def _guard(self, robot):
        host = self.host
        frame = host.live_frame
        if frame is not None and not isinstance(frame, dict):
            frame = frame.model_dump()
        if (not self.snapshot or host.sn != self.snapshot["sn"] or host.sn_edit.currentText().strip() != host.sn
                or (host.test_robot and host.test_robot != robot)
                or (frame and (frame.get("source_kind") == "simulated" or frame.get("robot_id") != robot))
                or (host.robot_results.sample and host.robot_results.sample != host.sn)):
            raise ValueError("请核对当前机器人和打开的样品 SN")
        records.check_binding(host.store, host.sn, robot, self.snapshot["cycle_id"])

    def show_gamepad(self):
        current = self.snapshot["checks"].get("gamepad", {})
        if "gamepad" in current:
            dialog = GamepadDialog(self.window(), self.host.sn, self.snapshot["capture"]["robot_id"], saved=current)
            dialog.exec()
            dialog.deleteLater()

    def run_check(self, kind, *, quick=True):
        host = self.host
        if host.busy or host.result_summary.busy or host.closing:
            return
        if any(c.currentData() for c in self.choices.values()) or self.note.text().strip() or self.av_note.text().strip():
            self.feedback.setText("本次测试还没有保存，请先保存或清空已填内容。")
            return
        context = dict(host.motor_maintenance_context() or {})
        robot = context.get("robot_id")
        if not robot or not context.get("connected") or not (context.get("tunnel") or context.get("station_url")):
            self.feedback.setText("请先在设备设置连接对应主控。")
            return
        try:
            self._guard(robot)
            ip = head_versions.head_ip(self.address.text())
        except (ValueError, sqlite3.Error) as error:
            self._failure(error)
            return
        sn, cid = host.sn, self.snapshot["cycle_id"]
        dialog = None
        if kind == "gamepad":
            dialog = GamepadDialog(self.window(), sn, robot, quick=quick)
            self.gamepad_dialog = dialog
            dialog.finished.connect(dialog.deleteLater)
            dialog.show()
            cancel, stop, progress = dialog.cancel, dialog.stop, dialog.updates.append

        def run():
            if kind == "gamepad":
                return head_gamepad_io.run(context, ip, cancel, stop, progress, quick=quick)
            if kind == "av":
                return head_check_io.quick(context, ip)
            if kind == "network":
                return head_network.run(context, ip)
            return head_versions.read(context, ip), None

        def failure(error):
            if self.snapshot and self.snapshot["sn"] == sn:
                self._show_network(self.snapshot["checks"].get("network"))
                if kind == "av":
                    self._show_av(self.snapshot["checks"].get("quick"), not self.snapshot["closed"])
            self._failure(error)
            self.feedback.setText("本次未保存，仍显示已有记录。" + self.feedback.text())
            if dialog:
                self.gamepad_dialog = None
                if not cancel.is_set():
                    dialog.complete(None, self.feedback.text())

        def saved(result):
            if dialog:
                self.gamepad_dialog = None
                if cancel.is_set() or result is None:
                    self.feedback.setText("本次手柄监听已取消，未保存。")
                    return
                boards, gamepad, warning = result
                if head_gamepad.is_quick(gamepad) != quick:
                    raise ValueError("手柄回执与本次测试模式不符，请重新测试")
            else:
                boards, data = result
            now = host.motor_maintenance_context() or {}
            if (host.sn != sn or not now.get("connected") or
                    any(context.get(k) != now.get(k) for k in LINK_KEYS)):
                raise ValueError("读取时 SN 或机器人连接发生变化，本次未保存")
            try:
                self._guard(robot)
                if head_versions.head_ip(self.address.text()) != ip or boards["head"]["address"] != ip:
                    raise ValueError("读取期间头板 IP 发生变化，请重新测试")
                if dialog:
                    records.save_gamepad(host.store, sn, robot, cid, boards, gamepad)
                elif kind == "av":
                    records.save_measurement(host.store, sn, robot, cid, boards, "av", data)
                else:
                    records.save_versions(host.store, sn, robot, cid, boards, pings=data)
            except sqlite3.Error as error:
                failure(error)
                return
            self.refresh()
            self.workbench.show_environment()
            if dialog:
                self.feedback.setText(("手柄穿透快检" if quick else "完整映射") + "已保存到电脑。" + warning)
                dialog.complete(gamepad, self.feedback.text())
            elif kind == "av":
                self.feedback.setText("已保存四项程序结果，请确认所见画面和听到的声音。" if assess_av(data)[0] == "pass" else
                                      "快检未通过或未完成，已保存本次实测。请查看音视频明细。")
            else:
                self.feedback.setText("三板版本及六个方向的结果已保存。" if kind == "network" else "已保存本次版本读取结果。")

        if kind == "av":
            self._show_av(running=True)
        if kind == "network":
            self._show_network(running=True)
        self.feedback.setText({"network": "正在读取版本并测试六个方向…",
                               "av": "正在运行四项头板音视频快检，请观察实机，看到提示时讲话…",
                               "gamepad": "正在进行手柄穿透快检…" if quick else "正在进行完整映射测试…",
                               "versions": "正在读取三板已安装的软件包…"}[kind])
        host._job(run, saved, on_error=failure)

    def save(self):
        if not self.snapshot or not self.snapshot["capture"]:
            return
        capture = self.snapshot["capture"]
        changes = {k: c.currentData() for k, c in self.choices.items() if c.currentData()}
        try:
            robot = capture["robot_id"]
            self._guard(robot)
            if head_versions.head_ip(self.address.text()) != capture["boards"]["head"]["address"]:
                raise ValueError("头板 IP 与本组版本不符，请核对地址，换板后需要重新读取版本")
            now = self.host.motor_maintenance_context() or {}
            if now.get("connected") and now.get("robot_id") != robot:
                raise ValueError("当前实机与读取版本时不一致，未保存测试结果")
            records.save_results(self.host.store, self.host.sn, robot, self.snapshot["cycle_id"],
                                 capture["id"], changes, self.note.text())
        except (ValueError, sqlite3.Error) as error:
            self._failure(error)
            return
        self._reset_form()
        self.refresh()
        self.feedback.setText("已保存本次结果 · " + "　".join(
            records.CHECKS[k][0] + " " + records.RESULTS[v] for k, v in changes.items()))

    def history(self):
        snap = self.snapshot
        dialog = QDialog(self)
        dialog.setWindowTitle(f"交互头联调 · {snap['cycle_id']} · 本轮历史")
        dialog.resize(970, 540)
        body = QVBoxLayout(dialog)
        table = _table(["工位时间", "版本记录", "项目", "实测结果", "备注或来源"])
        table.setWordWrap(True)
        table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        rows = list(records.details(snap))
        table.setRowCount(len(rows))
        for n, (at, ref, name, result, note) in enumerate(rows):
            for col, value in enumerate((_time(at), ref[:8], name, result, note)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(ref if col == 1 else value)
                cell.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                table.setItem(n, col, cell)
        for i, width in enumerate((205, 95, 115, 315, 210)):
            table.setColumnWidth(i, width)
        table.resizeRowsToContents()
        body.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        export = buttons.addButton("导出本轮 CSV", QDialogButtonBox.ButtonRole.ActionRole)

        def save_csv():
            directory = QFileDialog.getExistingDirectory(dialog, "导出交互头联调记录")
            if directory:
                try:
                    path = records.export_csv(snap, directory)
                except (OSError, ValueError) as error:
                    self._failure(error)
                else:
                    self.feedback.setText(f"已导出 {path}")
                dialog.accept()
        export.clicked.connect(save_csv)
        body.addWidget(buttons)
        dialog.exec()
        dialog.deleteLater()
