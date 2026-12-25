"""Native SYS-013 controller. Automatic inventory never starts motion or firmware work."""

import hashlib
import logging
import re
import threading
import time
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QVBoxLayout,
)

from . import desktop_hand_state as state
from . import dexhand_proof as proof
from . import ledger_sync
from .logging_setup import new_incident


def failure(host, msg):
    uid = new_incident()
    logging.getLogger("rp1.factory").warning(
        "hand.task_incomplete", extra={"incident": uid}, exc_info=True
    )
    host.notice.setText(f"{msg}（诊断编号 {uid}）")


def key(host, ctx):
    return (
        host.sn,
        ctx.get("robot_id"),
        ctx.get("generation"),
        ctx.get("relay_url"),
        id(ctx.get("tunnel")),
        host._image_link(),
    )


def available(host):
    if (
        host.busy
        or host.closing
        or host.closed
        or host.result_summary.busy
        or not host.sn
        or host.model.currentData() != 28
        or host.store.free_test
        or host._motion_active_id
        or getattr(host, "wifi_recording", False)
    ):
        return False
    window = host.window()
    if hasattr(window, "joint_inspection_panel") and hasattr(window, "factory_panel"):
        from .update_preflight import preflight

        if preflight(window, collector=True):
            return False
    return True


def active_context(host):
    ctx = host.motor_maintenance_context() or {}
    if not ctx.get("connected") or not ctx.get("robot_id"):
        raise ValueError("请先连接目标机器人")
    if not ctx.get("tunnel"):
        host.validate_motor_maintenance_context(ctx)
    binding = host.store.sn_identity(host.sn)
    if binding and binding != {"robot_id": ctx["robot_id"], "source_kind": "ros2"}:
        raise ValueError("当前 SN 绑定的机器人与连接身份不符")
    return ctx


def refresh(host):
    if not hasattr(host, "hand_cards"):
        return
    if not host.sn or host.model.currentData() != 28:
        host.hand_cards.setText("选择 28 轴样品后读取左右手身份")
        return
    records = state.latest(host.store, host.sn)
    policy = state.policy_for(host.store, host.sn)
    rows = []
    ctx = host.motor_maintenance_context() or {}
    for side, label in state.SIDES.items():
        item = records.get(side)
        d = state.device_for(host.store, host.sn, side, ctx.get("robot_id"))
        live = bool(
            d
            and host.hand_probe_key == key(host, ctx)
            and side in getattr(host, "hand_live", set())
        )
        rule = policy.get("rules", {}).get(side)
        target = proof.version(rule["target"]) if rule else "未配置"
        verdict = item["verdict"] if item else "未测试"
        if item and (reason := state.eligible(host.store, host.sn, item, policy)):
            verdict = "待复测 · " + reason
        d = d or (item or {}).get("device")
        detail = f"{d['serial']}  {proof.version(d['version'])}" if d else "未读取"
        rows.append(f"{label} · {'实机' if live else '历史'}  {detail}   目标 {target}   {verdict}")
    host.hand_cards.setText("\n".join(rows))


def auto_probe(host):
    if host.hand_cancel is not None:
        ctx = host.motor_maintenance_context() or {}
        if host.hand_probe_key != key(host, ctx) or not ctx.get("connected"):
            host.hand_cancel.set()
        return
    if not host.sn or host.model.currentData() != 28 or not host._image_link() or host.closing:
        return
    if getattr(host, "hand_probe_after", 0) > time.monotonic():
        return
    host.hand_probe_after = time.monotonic() + 8
    ctx = host.motor_maintenance_context() or {}
    if (
        not ctx.get("station_token_file")
        or not ctx.get("connected")
        or host.hand_probe_key == key(host, ctx)
        or not available(host)
    ):
        return
    if getattr(host, "robot_results", None) and getattr(
        host.robot_results, "observer_pending", None
    ):
        return
    start(host, "probe", auto=True)


def start(host, action, auto=False):
    from .dexhand_transport import observe
    from .hand_inventory import request

    if not available(host):
        if not auto:
            host.notice.setText("请确认 28 轴样品，等待当前记录、保存或维护完成。")
        return
    try:
        ctx = active_context(host)
    except ValueError as exc:
        if not auto:
            failure(host, str(exc))
        return
    sn, robot = host.sn, ctx["robot_id"]
    session = key(host, ctx)
    ledger_sync.ensure(host.store)
    cid, cycle, _ = ledger_sync.current_cycle(host.store, sn)
    if action != "probe" and cycle == "CLOSED":
        host.notice.setText("当前轮次已关闭，请核对返修轮次。")
        return
    policy = state.policy_for(host.store, sn)
    cancel = threading.Event()
    password = ""
    direct = bool(ctx.get("tunnel"))
    if not direct and (action != "probe" or not ctx.get("station_token_file")):
        if auto:
            return
        password, ok = QInputDialog.getText(
            host, "连接灵巧手", f"{sn} · {robot} 的 SSH 密码", QLineEdit.EchoMode.Password
        )
        if not ok or not password:
            return

    def current():
        return not host.closing and session == key(host, host.motor_maintenance_context() or {})

    def scan():
        if not direct and ctx.get("station_token_file"):
            return request(ctx)
        return dict(
            hands={s: observe(ctx, password, s, cancel, host.hand_phase.emit) for s in state.SIDES}
        )

    devices = {}

    def scanned(reply):
        if not current():
            return
        host.hand_live = set()
        if reply.get("deferred"):
            host.notice.setText("工位采集、记录或维护中，暂缓身份读取。")
            host.hand_probe_after = time.monotonic() + 12
            return
        errors = []
        for side, record in reply["hands"].items():
            try:
                state.remember_probe(host.store, sn, robot, side, record)
                host.hand_live.add(side)
                devices[side] = record["device"]
            except ValueError as exc:
                errors.append(state.SIDES[side] + " " + str(exc))
        host.hand_probe_key = session
        host.refresh_local()
        if errors:
            failure(host, "；".join(errors))
        else:
            host.notice.setText("已自动识别左右手 SN 和固件版本。")

    def test():
        if not current() or action == "probe" or not devices or not available(host):
            return
        if action == "pending" and set(devices) != set(state.SIDES):
            host.notice.setText("两侧身份未全部确认，请重新读取，或单独复测已识别的一侧。")
            return
        records = state.latest(host.store, sn)
        sides = (
            [action]
            if action in state.SIDES
            else [
                s
                for s in state.SIDES
                if s not in records
                or records[s]["verdict"] != "通过"
                or state.eligible(host.store, sn, records[s], policy)
            ]
        )
        if not sides:
            host.notice.setText("两侧已有有效结果。如需复测，点击对应手别。")
            return
        summary = []
        links = {}
        for s in sides:
            label = state.SIDES[s]
            d = devices.get(s)
            if not d:
                host.notice.setText(label + "身份未确认，请重新读取后再测。")
                return
            links[s] = proof.association(policy, s, d)
            issue = proof.restriction(policy, s, d["serial"], d["version"], **links[s])
            if issue:
                QMessageBox.warning(host, "灵巧手测试条件", label + issue)
                return
            summary.append(label + "  " + d["serial"] + "  " + proof.version(d["version"]))
        if len({d["serial"] for d in devices.values()}) != len(devices):
            host.notice.setText("左右手 SN 相同，请检查接线和身份。")
            return
        answer = QMessageBox.question(
            host,
            "确认空载动作测试",
            "\n".join(
                [
                    sn + " · " + robot,
                    *summary,
                    "每侧先做 30 秒通信检查，再使能、回零并动作 10 秒。"
                    "请确认手臂固定、全程空载、活动范围内无人或障碍物，其他控制与维护已停止。",
                ]
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if (
            answer != QMessageBox.StandardButton.Yes
            or not current()
            or not available(host)
            or state.policy_for(host.store, sn) != policy
            or ledger_sync.current_cycle(host.store, sn)[0] != cid
        ):
            return
        dialog = QProgressDialog("准备测试", "停止测试", 0, 0, host)
        dialog.setWindowTitle(f"SYS-013 · {sn} · {robot}")
        dialog.setMinimumDuration(0)
        host.hand_progress = dialog
        host.hand_cancel = cancel
        dialog.canceled.connect(cancel.set)
        dialog.show()

        def finish():
            host.hand_progress = host.hand_cancel = None
            dialog.close()
            dialog.deleteLater()

        def execute():
            saved = []
            for s in sides:
                if cancel.is_set():
                    break
                host.hand_phase.emit(s)
                raw = observe(ctx, password, s, cancel, host.hand_phase.emit, device=devices[s])
                raw.update(
                    schema=2,
                    cycle_id=cid,
                    **links[s],
                    policy_digest=policy.get("digest"),
                    rule_version=1,
                    test_id=str(uuid4()),
                )
                previous = (records.get(s) or {}).get("device") or {}
                if previous.get("serial") and previous["serial"] != devices[s]["serial"]:
                    raw["previous_serial"] = previous["serial"]
                if raw.get("device") != devices[s]:
                    raw.update(issue="实物身份变化或回执不完整，需核对", outcome="cancelled")
                saved.append(host.store.save_dexhand(sn, robot, "ros2", raw))
                if (
                    not raw.get("disabled")
                    or raw.get("outcome") != "finished"
                    or raw.get("issue")
                    or saved[-1]["verdict"] != "通过"
                ):
                    break
            return saved

        def done(entries):
            finish()
            if current():
                host.refresh_local()
                host.notice.setText(
                    "  /  ".join(state.SIDES[i["side"]] + " " + i["verdict"] for i in entries)
                    or "本次已取消"
                )
                if any(not i.get("disabled_confirmed") for i in entries):
                    QMessageBox.warning(host, "请核对失能状态", "未取得完整失能确认，请现场核实。")

        def failed(exc):
            finish()
            failure(host, "未完成测试，请核对已保存的分侧记录及六轴失能情况。")

        host._job(execute, done, on_error=failed)

    def failed(exc):
        if current():
            host.hand_probe_key = session
            host.hand_live = set()
            refresh(host)
            failure(host, "手部身份读取未完成，请核对连接或本机工位服务。")

    host._job(
        scan, scanned, on_error=failed, after_success=test, progress="正在只读核对左右手身份与版本…"
    )


def manage(host):
    service = getattr(host, "hand_platform", None)
    if not service:
        host.notice.setText("请登录量产平台并打开 28 轴样品。")
        return
    sn = host.sn

    def loaded(data):
        if host.sn != sn:
            return
        host.refresh_local()
        policy = data["hand_policy"]
        dia = QDialog(host)
        dia.setWindowTitle("DH116S · 版本与安装登记")
        dia.setMinimumWidth(580)
        form = QFormLayout(dia)
        form.addRow(QLabel(sn + " · 此处只登记，不会向设备写入固件。"))
        side = QComboBox()
        for k, v in state.SIDES.items():
            side.addItem(v, k)
        form.addRow("手别", side)
        summary = QLabel()
        summary.setTextFormat(Qt.TextFormat.PlainText)
        summary.setWordWrap(True)
        form.addRow(summary)
        kind = QComboBox()
        for k, v in (
            ("bind", "初次绑定"),
            ("replace", "更换灵巧手"),
            ("upgrade", "外部工具升级已完成"),
            ("reflash", "同版本重刷已完成"),
            ("rule", "管理员 · 登记批准版本清单"),
        ):
            kind.addItem(v, k)
        form.addRow("操作", kind)
        hardware = QLineEdit()
        hardware.setPlaceholderText("核对物料标签，例如 H6E001")
        form.addRow("硬件代号", hardware)
        serial = QLineEdit()
        serial.setReadOnly(True)
        form.addRow("实机手部 SN", serial)
        prefix = QLineEdit(sn)
        form.addRow("适用整机 SN 前缀", prefix)
        allowed = QLineEdit()
        allowed.setPlaceholderText("附加允许版本，例如 1.22,1.23。留空仅允许目标版本")
        form.addRow("附加版本", allowed)
        reason = QLineEdit()
        form.addRow("依据或工单号", reason)

        def update():
            s = side.currentData()
            rule = policy.get("rules", {}).get(s)
            hand = policy.get("installations", {}).get(s)
            summary.setText(
                (
                    "维护记录  "
                    + hand["serial"]
                    + "  "
                    + proof.version(hand["version"])
                    + "  "
                    + hand["hardware"]
                    + "  "
                    + hand["id"]
                    if hand
                    else "暂无维护记录"
                )
                + "\n"
                + (
                    "适用前缀 "
                    + rule["prefix"]
                    + "  允许 "
                    + ", ".join(map(proof.version, rule["allowed"]))
                    if rule
                    else "尚无批准版本清单"
                )
            )
            mode = kind.currentData() == "rule"
            prefix.setEnabled(mode)
            allowed.setEnabled(mode)
            ctx = host.motor_maintenance_context() or {}
            device = state.device_for(host.store, sn, s, ctx.get("robot_id"))
            live = host.hand_probe_key == key(host, ctx) and s in getattr(host, "hand_live", set())
            serial.setText(device["serial"] if device and live else "")
            serial.setPlaceholderText("请先重新读取")
            serial.setEnabled(not mode)

        kind.currentIndexChanged.connect(update)
        side.currentIndexChanged.connect(update)
        update()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dia.accept)
        buttons.rejected.connect(dia.reject)
        form.addRow(buttons)
        accepted = dia.exec()
        if not accepted or sn != host.sn:
            dia.deleteLater()
            return
        s, mode = side.currentData(), kind.currentData()
        try:
            record = dict(
                id=str(uuid4()),
                side=s,
                hardware=hardware.text().strip().upper(),
                reason=reason.text().strip(),
            )
            if not re.fullmatch("[A-Z0-9]{1,24}", record["hardware"]) or len(record["reason"]) < 2:
                raise ValueError("请核对硬件代号和变更依据")
            if mode == "rule":
                suffix = "rules"
                path = QFileDialog.getOpenFileName(
                    host, "选择已审核的原始固件，仅在本机计算散列", "", "固件 (*.upd)"
                )[0]
                if not path:
                    return
                file = Path(path)
                pattern = (
                    "DH116S"
                    + s[0].upper()
                    + "-CANFD-APP-"
                    + record["hardware"]
                    + r"-V(\d{1,3})\.(\d{2})\.upd"
                )
                match = re.fullmatch(pattern, file.name)
                if (
                    not match
                    or file.is_symlink()
                    or not 0 < file.stat().st_size <= 16 * 1024 * 1024
                ):
                    raise ValueError("原始固件名、手别、硬件代号或大小不符")
                binary = file.read_bytes()
                target = int(match[1]) * 100 + int(match[2])
                versions = {target}
                for v in allowed.text().upper().replace("，", ",").split(","):
                    if v.strip():
                        if not re.fullmatch(r"V?\d{1,3}\.\d{2}", v.strip()):
                            raise ValueError("版本请使用 1.22 格式")
                        versions.add(int(v.strip().lstrip("V").replace(".", "")))
                scope = prefix.text().strip()
                if not sn.startswith(scope) or len(scope) < 3:
                    raise ValueError("适用前缀须匹配所选 SN，且至少 3 位")
                before = policy.get("rules", {}).get(s, {})
                record.update(
                    prefix=scope,
                    filename=file.name,
                    target=target,
                    allowed=sorted(versions),
                    sha256=hashlib.sha256(binary).hexdigest(),
                    size=len(binary),
                    previous=before["id"] if before.get("prefix") == scope else None,
                )
                note = f"适用所有以 {scope} 开头的整机。\n{file.name}\nSHA-256 {record['sha256']}\n请对照批准文件核实。"
            else:
                suffix = "installations"
                ctx = active_context(host)
                device = state.device_for(host.store, sn, s, ctx["robot_id"])
                if not device or host.hand_probe_key != key(host, ctx) or s not in host.hand_live:
                    raise ValueError("请先在本次连接中重新读取手部身份")
                if device["serial"] != serial.text().upper().strip():
                    raise ValueError("连接期间手部身份已变化，请重新读取")
                record.update(
                    serial=device["serial"],
                    version=device["version"],
                    robot_id=ctx["robot_id"],
                    operation=mode,
                    previous=policy.get("installations", {}).get(s, {}).get("id"),
                )
                note = f"{device['serial']}  {proof.version(device['version'])}\n登记后该侧需重新完成通信和动作验收。"
            if (
                QMessageBox.question(
                    host,
                    "确认登记 " + state.SIDES[s],
                    note,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                == QMessageBox.StandardButton.Yes
                and host.sn == sn
            ):
                service(
                    "ledger_hand_" + suffix,
                    {"sn": sn, "record": record},
                    lambda _: host.refresh_local() if host.sn == sn else None,
                )
        except (OSError, ValueError) as exc:
            failure(host, str(exc))
        finally:
            dia.deleteLater()

    service("ledger_hand_policy", {"sn": sn}, loaded)


def curves(host):
    import numpy as np
    import pyqtgraph as pg

    from .dexhand_test import AXES, _sdk_position

    sn = host.sn
    latest = state.latest(host.store, sn)
    if not latest:
        host.notice.setText("当前轮次未找到原件，请先同步。")
        return
    dlg = QDialog(host)
    dlg.setWindowTitle("SYS-013 · " + sn + " · 采集曲线")
    dlg.resize(980, 640)
    layout = QVBoxLayout(dlg)
    side = QComboBox()
    for k in latest:
        side.addItem(state.SIDES[k] + " · " + latest[k]["verdict"], k)
    metric = QComboBox()
    metric.addItems(
        ["目标与反馈位置", "速度 · SDK 位置量", "电流 · SDK 原值", "状态字", "通信响应 · ms"]
    )
    note = QLabel()
    note.setWordWrap(True)
    note.setTextFormat(Qt.TextFormat.PlainText)
    canvas = pg.PlotWidget(background="w")
    canvas.setLabel("bottom", "时间", units="s")
    canvas.addLegend()
    canvas.showGrid(x=True, y=True, alpha=0.18)
    for widget in (side, metric, note, canvas):
        layout.addWidget(widget)

    def draw():
        canvas.clear()
        item = latest[side.currentData()]
        try:
            raw = state.read_raw(host.store, sn, item)
            signal = raw.get("signals", [])
            points = raw["samples"]
            mode = metric.currentIndex()
            log = proof.health_view(raw.get("health", {}))
            note.setText(
                f"{item['ended_at']} · 位置帧 {raw['position_frames']} · 状态帧 {raw['status_frames']} · "
                f"通信 {log['successful']}/{log['attempted']} · P50 {log['p50']} / P95 {log['p95']} / 最大 {log['maximum']} ms · 温度未采集"
            )
            if mode == 4:
                if not log["points"]:
                    raise ValueError("该次没有通信采样")
                canvas.plot(
                    *map(list, zip(*log["points"])), pen=pg.mkPen("#2464bd", width=2), name="RTT"
                )
                return
            if not points or (mode and len(signal) != len(points)):
                raise ValueError("原件没有所选信号，历史数据无法补绘")
            for i, label in enumerate(AXES):
                color = pg.intColor(i, 6, values=1, maxValue=170)

                def curve(source):
                    times = []
                    values = []
                    for j, (t, cmd, pos) in enumerate(points):
                        if times and t - times[-1] > 0.101:
                            times.append(t)
                            values.append(np.nan)
                        times.append(t)
                        values.append(
                            signal[j][mode - 1][i]
                            if mode
                            else cmd[i]
                            if source
                            else _sdk_position(pos[i])
                            if pos[i] != 20000
                            else np.nan
                        )
                    canvas.plot(
                        times,
                        values,
                        connect="finite",
                        name=label + (" 目标" if source else ""),
                        pen=pg.mkPen(
                            color,
                            width=1 if source else 2,
                            style=Qt.PenStyle.DashLine if source else Qt.PenStyle.SolidLine,
                        ),
                    )

                if not mode:
                    curve(True)
                curve(False)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            note.setText(str(exc))

    side.currentIndexChanged.connect(draw)
    metric.currentIndexChanged.connect(draw)
    try:
        draw()
        dlg.exec()
    finally:
        side.currentIndexChanged.disconnect(draw)
        metric.currentIndexChanged.disconnect(draw)
        canvas.clear()
        canvas.close()
        canvas.deleteLater()
        dlg.deleteLater()
