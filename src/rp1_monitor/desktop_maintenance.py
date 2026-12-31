"""Connection-scoped maintenance, independent of results, preview and the selected tab."""

import logging
import time
from pathlib import Path

import httpx
from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QInputDialog

from .desktop_connection import local_endpoint, station_control_token
from .logging_setup import new_incident, scrub

LABELS = {
    "install": "安装",
    "repair": "修复",
    "update": "更新",
    "start": "启动",
    "restart": "恢复通信",
}


def enroll(parent, result):
    robot = result.get("robot_id")
    if not robot:
        robot, ok = QInputDialog.getText(parent, "首次连接新机", "请核对铭牌并填写机器人编号")
        if not ok or not robot.strip():
            return None
    sn, ok = QInputDialog.getText(
        parent,
        "首次安装受管采集端",
        f"机器人 {robot}\nSSH {result['host_pin']}\n请核对实机，填写样品 SN 并确认授权安装离线采集端",
    )
    if ok and sn.strip():
        return dict(
            robot_id=robot.strip(),
            sn=sn.strip(),
            machine=result["machine"],
            host_pin=result["host_pin"],
        )


def request(url, token_file, body):
    headers = {
        "Authorization": "Bearer " + Path(token_file).read_text().strip(),
        "X-RP1-Station-Token": station_control_token(token_file),
    }
    with httpx.Client(timeout=480, trust_env=False, follow_redirects=False) as client:
        response = client.post(
            local_endpoint(url) + "/api/v1/station/observer-maintenance", json=body, headers=headers
        )
        result = response.json()
        if response.status_code != 200 or not isinstance(result.get("plan"), str):
            raise ValueError(result.get("detail") or "采集维护回执无效")
        return result


class Review(QThread):
    result = Signal(dict)

    def __init__(self, url, token_file, body):
        super().__init__()
        self.args = (url, token_file, body)

    def run(self):
        try:
            response = request(*self.args)
        except Exception as exc:
            incident = new_incident()
            logging.getLogger("rp1.desktop").exception(
                "collector.review_failed", extra={"incident": incident}
            )
            response = {"plan": "retry", "reason": f"{scrub(exc)[:280]}（诊断编号 {incident}）"}
        self.result.emit(response)


def blocker(window):
    from .update_preflight import preflight

    if not window.isEnabled() or not hasattr(window, "factory_panel"):
        return "无法确认工作台状态"
    dialog = getattr(window, "collector_dialog", None)
    if dialog and dialog.isVisible():
        return "正在手动管理采集端"
    board = getattr(getattr(window, "operations_panel", None), "board_panel", None)
    if board and board.batch_active:
        return "板端自检中"
    blockers = preflight(window, collector=True)
    return blockers[0].reason if blockers else ""


class MaintenanceDriver(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.due = {}
        self.failures = {}
        self.worker = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(2000)

    def refresh(self):
        live = {row.get("relay_url") for row in self.window.station_connections.values()}
        for url in set(self.due) - live:
            self.due.pop(url, None)
            self.failures.pop(url, None)
        self.show_status()
        QTimer.singleShot(0, self.tick)

    def show_status(self):
        w = self.window
        lines = []
        for robot, row in w.station_connections.items():
            if row.get("maintenance") and (not w.test_robot or robot == w.test_robot):
                report = row["maintenance"]
                reason = row.get("maintenance_note") or report.get("reason", "")
                version = report.get("version") or ("未安装" if report["plan"] == "install" else "版本待核对")
                target = report.get("target")
                if target and target != version:
                    version += " · 内置 " + target
                if report.get("healthy") and report["plan"] != "healthy":
                    version += " · 采集通信正常"
                lines.append(f"{robot} · 采集端 {version} · {reason}")
        w.maintenance_status.setText("\n".join(lines))

    def tick(self):
        w = self.window
        if self.worker or w._closing or not w.station_url or not w.station_token_file:
            return
        for robot, row in w.station_connections.items():
            report, url = row.get("maintenance"), row.get("relay_url")
            if (
                not report
                or not url
                or w.test_robot
                and w.test_robot != robot
                or self.due.get(url, 0) > time.monotonic()
            ):
                continue
            plan = report["plan"]
            approve = plan if plan in LABELS else None
            if approve:
                try:
                    reason = blocker(w)
                except Exception:
                    incident = new_incident()
                    logging.getLogger("rp1.desktop").exception(
                        "collector.preflight", extra={"incident": incident}
                    )
                    reason = f"无法确认空闲状态（诊断编号 {incident}）"
                if reason:
                    row["maintenance_note"] = f"暂缓{LABELS[plan]}，{reason}"
                    self.due[url] = time.monotonic() + 6
                    self.show_status()
                    continue
            self.run_review(robot, url, approve)
            break

    def run_review(self, robot, url, approve):
        from .desktop import _PROBES

        w = self.window
        self.current = (robot, url, approve)
        if approve:
            w.connection_label.setText(f"{robot} 采集端正在{LABELS[approve]}，请保持连接")
            w.setEnabled(False)
        body = dict(robot_id=robot, relay_url=url, approve=approve)
        self.worker = Review(w.station_url, w.station_token_file, body)
        _PROBES.add(self.worker)
        self.worker.result.connect(self.done)
        self.worker.finished.connect(self.finished)
        self.worker.start()

    def done(self, result):
        w = self.window
        robot, url, approve = self.current
        row = w.station_connections.get(robot)
        if w._closing or not row or row.get("relay_url") != url:
            return
        plan = result["plan"]
        if plan in {"retry", "defer"}:
            count = min(6, self.failures.get(url, 0) + 1)
            self.failures[url] = count
            delay = min(120, 5 * 2 ** (count - 1))
            row["maintenance_note"] = f"{result['reason']}，{delay} 秒后复查"
            for key in ("version", "target"):
                result.setdefault(key, row["maintenance"].get(key))
        else:
            if plan not in LABELS:
                self.failures.pop(url, None)
            delay = 60 if plan in {"healthy", "newer"} else 2
            row["maintenance_note"] = ""
            row["connected"] = True
        self.due[url] = time.monotonic() + delay
        row["maintenance"] = result
        if result.get("completed"):
            row["maintenance_note"] = f"{LABELS[result['completed']]}完成，已核对新进程和通信"
        self.show_status()
        if approve or plan in {"retry", "defer"}:
            w.connection_label.setText(
                f"{robot} · " + (row["maintenance_note"] or result.get("reason", ""))
            )
        if (
            result.get("healthy")
            and w.station_robots.currentData() == robot
            and w.pending_collector_preview == (url, w.connection_generation)
        ):
            w.pending_collector_preview = None
            w.attach_station_connection(row)

    def finished(self):
        from .desktop import _PROBES

        _PROBES.discard(self.worker)
        self.worker.deleteLater()
        self.worker = None
        if self.current[2] and not self.window._closing:
            self.window.setEnabled(True)
