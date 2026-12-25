"""Read the connected robot's sample and display its portable, read-only results."""

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .robot_result_sync import generation, is_pending, synchronize


class RobotResultsPanel(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.worker = None
        self.merging = False
        self.observer_pending = None
        self.observer_attempts = set()
        self.observer_retry = 0
        self.observer_note = ""
        self.key = None
        self.sample = ""
        self.entries = {}
        self.version = -1
        self.next_read = self.retry_at = 0
        self.status = QLabel("连接机器人后读取已登记的样品 SN 和最新测试结果。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["项目 / 子项", "测试内容", "机器人端记录", "记录时间", "来源"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("选择项目查看机器人保存的结果、测试人员和备注。")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("这里显示上次从机器人读到的记录。本机修改和台账同步状态请看「结果与提交」。"))
        layout.addWidget(self.table, 2)
        layout.addWidget(self.detail, 1)
        self.table.currentCellChanged.connect(self._show_detail)

    def _show_detail(self, index, *_args):
        item = self.table.item(index, 0) if index >= 0 else None
        entry = self.entries.get(item.text()) if item else None
        if not entry:
            self.detail.clear()
            return
        from .factory_result_summary import child_summary

        row = entry["row"]
        summary = child_summary((e["row"] for e in self.entries.values()), row["case_code"]) if row["level"] == "项目" else ""
        self.detail.setPlainText("\n".join(filter(None, (
            summary, ("机器人父项记录：" if summary else "") + row.get("actual_result", ""), row.get("soc_summary"),
            f"测试人员：{row['operator']}" if row.get("operator") else "",
            f"备注：{row['notes']}" if row.get("notes") else "",
            f"记录 ID：{entry['record_id']}",
        ))))

    def _render(self, entries):
        self.entries = entries
        self.table.setRowCount(len(entries))
        for index, (key, entry) in enumerate(sorted(entries.items())):
            row = entry["row"]
            for column, value in enumerate((key, row.get("test_name"), row["verdict"], entry["observed_at"], row["source_kind"])):
                self.table.setItem(index, column, QTableWidgetItem(str(value or "")))
        if entries and self.table.currentRow() < 0:
            self.table.selectRow(0)
        self._show_detail(self.table.currentRow())

    def _wireless_entries(self, sn, robot):
        from .factory_test_catalog import WIFI_CASES
        from .wifi_results import outcome, summary

        entries = {}
        for record in self.host.store.wifi_history(sn):
            code = record["code"]
            if (code in entries or record["robot_id"] != robot
                    or not (record.get("on_robot") or record.get("robot_summary"))):
                continue
            image = record["image"]
            row = dict(case_code=code, test_name=WIFI_CASES[code], level="专项", source_kind="ros2",
                       verdict=outcome(record) + "（历史）", actual_result=summary(record),
                       notes=f"测量镜像 {image['version']} · {image['uuid']}。当前镜像请在整机清单中核验。")
            entries[code] = dict(row_key=code, observed_at=record["saved"], record_id=record["measurement_id"], row=row)
        return entries

    def _connection(self):
        host = self.host
        frame = host.live_frame
        if (frame is None or host.live_frame_received is None
                or time.monotonic() - host.live_frame_received > 3):
            return None, None
        if not isinstance(frame, dict):
            frame = frame.model_dump()
        if frame.get("source_kind") != "ros2" or frame.get("upload", {}).get("collector_connected") is False:
            return None, None
        context = host.deploy_context_provider() or {}
        if (not context.get("connected") or not context.get("station_url") or not context.get("station_token_file")
                or not context.get("relay_url") or context.get("robot_id") != frame.get("robot_id")
                or context["relay_url"].rstrip("/") != host.source_provider().rstrip("/")
                or (host.test_robot and host.test_robot != context["robot_id"])):
            return None, None
        key = tuple(context.get(field) for field in ("robot_id", "relay_url", "station_url", "station_token_file", "generation"))
        return key, dict(context)

    def disconnected(self):
        self.observer_pending = None
        self.observer_retry = 0
        self.key = None
        self.sample = ""
        self.next_read = self.retry_at = 0
        if self.entries:
            self._render({})
            self.host.refresh_case_status()
        self._offline_status()

    def _offline_status(self):
        sn = self.host.sn
        frame = self.host.live_frame
        if frame is not None and not isinstance(frame, dict):
            frame = frame.model_dump()
        if (frame and frame.get("source_kind") == "simulated"
                or sn and (self.host.store.sn_identity(sn) or {}).get("source_kind") == "simulated"):
            self.status.setText("SIMULATED · 模拟结果仅保存在本机。")
            return
        pending = sn and is_pending(self.host.store, sn)
        self.status.setText(f"SN {sn} · 待同步到机器人。请在设备设置接回登记此 SN 的机器人。"
                            if pending else "连接机器人后读取已登记的样品 SN 和最新测试结果。")

    def _update_observer(self, key, context):
        from . import observer_update
        from .desktop_factory import _WORKERS, FactoryJob
        from .ledger_evidence import incident
        from .update_preflight import preflight

        window = self.window()
        version, sn = self.observer_pending
        identity = (key[0], version, sn)
        self.observer_retry = time.monotonic() + 10
        if identity in self.observer_attempts or not hasattr(window, "joint_inspection_panel"):
            self.observer_pending = None
            return False
        if (not window.isEnabled() or preflight(window, collector=True)
                or getattr(getattr(window, "operations_panel", None), "board_panel", None)
                and window.operations_panel.board_panel.batch_active):
            self.status.setText(f"采集端 {version} 有更新，等待测试、保存、上传或维护结束。")
            return False
        self.observer_attempts.add(identity)
        self.observer_pending = None
        window.setEnabled(False)
        self.status.setText(f"正在更新 {key[0]} 采集端 {version} → {observer_update.TARGET}，请保持连接…")
        worker = FactoryJob(lambda: observer_update.request(context, version, sn))
        self.worker = worker
        _WORKERS.add(worker)

        def done(reply):
            if reply.get("deferred"):
                self.observer_attempts.discard(identity)
                self.observer_pending = (version, sn)
                self.observer_note = "记录或维护未结束，采集端更新已延后"
            else:
                self.observer_note = f"采集端 {reply['version']} 已重启并验证重连"
            self.status.setText(self.observer_note)

        def failed(exc):
            self.observer_note = incident(f"采集端自动更新未确认，请核对设备设置。{exc}")
            self.status.setText(self.observer_note)

        def finished():
            self.worker = None
            self.next_read = 0
            _WORKERS.discard(worker)
            worker.deleteLater()
            window.setEnabled(True)

        worker.completed.connect(done)
        worker.failed.connect(failed)
        worker.finished.connect(finished)
        worker.start()
        return True

    def poll(self):
        from .desktop_factory import FactoryJob

        host = self.host
        if self.merging or host.closing or host.closed or host.busy or host.result_summary.busy or self.worker:
            return
        key, context = self._connection()
        if not key:
            if self.key:
                self.disconnected()
            else:
                self._offline_status()
            return
        if key != self.key:
            self.disconnected()
            self.key = key
            self.observer_note = ""
            self.status.setText(f"{key[0]} · 正在读取机器人登记的 SN 和最新测试结果…")
        now = time.monotonic()
        if self.observer_pending and now >= self.observer_retry and self._update_observer(key, context):
            return
        if now < self.retry_at:
            return
        if now < self.next_read:
            if not self.sample or self.version == generation(host.store, self.sample):
                return
            self.status.setText(f"SN {self.sample} · 本机结果已保存，正在同步到机器人 {key[0]}…")
        worker = FactoryJob(lambda: synchronize(host.store, context))
        self.worker = worker

        def current():
            return not host.closing and self.key == key and self._connection()[0] == key

        def done(value):
            if not current():
                return
            result, self.version = value
            if version := result.get("observer_version"):
                from .ledger_evidence import incident
                from .observer_update import outdated
                try:
                    self.observer_pending = (version, result["sn"]) if outdated(version) else None
                except ValueError as exc:
                    self.observer_note = incident(str(exc))
            self.next_read = time.monotonic() + 45
            sn = result["sn"] or ""
            self.sample = sn
            if not sn:
                self._render({})
                self.status.setText(f"{key[0]} · 机器人尚未登记样品 SN。可在采集端管理中登记，当前结果保存在本机。")
                return
            entries = {entry["row_key"]: entry for entry in result["entries"]}
            ledger = result.get("ledger") or {}
            if ledger.get("wireless_count"):
                entries.update(self._wireless_entries(sn, key[0]))
            if not host.busy and not host.result_summary.busy:
                if host.sn != sn:
                    host.activate_sn(sn)
                elif self.entries != entries:
                    host.refresh_local()
            else:
                self.next_read = 0
            self._render(entries)
            if ledger.get("state") in {"identity_conflict", "needs_identity", "cycle_behind"}:
                reason = ledger.get("message") or "请按铭牌核对并确认机器人档案 SN。"
                self.status.setText(f"{key[0]} · SN {sn} · 同步已暂停。{reason}")
                host.refresh_case_status()
                return
            info = f"已读取机器人 {key[0]} · 样品 SN {sn} · {len(self.entries)} 条最新项目及子项结果"
            if ledger.get("wireless_issue"):
                info += " · " + ledger["wireless_issue"]
            elif ledger.get("wireless_count"):
                info += f" · 无线历史 {ledger['wireless_count']} 条"
            elif ledger and "wireless_count" not in ledger:
                info += " · 无线档案待同步"
            self.status.setText(info + (" · " + self.observer_note if self.observer_note else ""))
            host.refresh_case_status()
            check = getattr(host, "on_backup_check", None)
            if check and host.sn == sn and not host.busy and ledger.get("archive_id"):
                check(sn, key, ledger["archive_id"])

        def failed(exc):
            if current():
                self.retry_at = time.monotonic() + 5
                self.next_read = 0
                self.status.setText(f"机器人 {key[0]} 的结果待核对 / 待同步：{exc}。本机已保存的数据可在重连后重试。")

        def finished():
            self.worker = None
            worker.deleteLater()

        worker.completed.connect(done)
        worker.failed.connect(failed)
        worker.finished.connect(finished)
        worker.start()
