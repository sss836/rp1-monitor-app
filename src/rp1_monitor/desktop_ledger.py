"""Robot test ledger tab: union with the platform and the executor's explicit final submission.

Only the "全部测试完成并上传" decision asks the platform to render the report and send the
Feishu message. Pending items are listed with their original verdict for the executor; the
report distinguishes untested items, retests and reviews and never the word for a failed verdict.
"""

from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .factory_bridge import valid_report_uploader
from .ledger_sync import submission_issue

STATES = {"NEW": "尚未上传", "OPEN": "测试中", "SUBMITTED": "已最终提交", "CLOSED": "已关闭"}
ROBOT_STATES = {
    "synced": "已与机器人档案合并", "created": "已在机器人建立测试档案", "needs_identity": "机器人档案缺失，需确认 SN",
    "identity_conflict": "机器人档案身份冲突，请核对铭牌", "bound": "已核对机器人档案",
    "cycle_behind": "机器人上有更新的测试轮次", "unsupported_sn": "SN 不支持测试台账", "error": "机器人档案暂不可用",
}


def head_backup_notice(backup):
    """Keep support for separate workstation, backup-only and formal-report contracts."""
    if backup.get("head_scope") == "workstation":
        return "SYS-016 交互头数据保存在本机，未上传平台。请在「交互头联调」核对 RK3588 留档回执。"
    if backup.get("head_scope") == "platform" and backup.get("fingerprint"):
        if (review := backup.get("head_review")) and backup.get("complete"):
            checks = review["checks"]
            kind = {"quick": "（快检）", "full": "（完整检测）"}.get(review["mode"], "")
            if review.get("schema") == 2:
                return (f"交互头原件已上传平台。SYS-014 头板 Wi-Fi {checks['head_wifi']}。"
                        f"SYS-016 {review['status']} · 版本 {checks['versions']} · 三板互通 {checks['network']} · "
                        f"手柄穿透{kind} {checks['gamepad']} · 头部快检 {checks['quick']} · "
                        f"Yaw {checks['yaw']} · Pitch {checks['pitch']}。")
            return (f"SYS-016 交互头原件已上传平台，正式 PDF 单列专项结论「{review['status']}」。"
                    f"三板互通 {checks['network']} · 头部快检 {checks['quick']} · 手柄映射{kind} {checks['gamepad']}。")
        return "SYS-016 交互头原件已上传平台，联调结果请查看本机报告。"
    return ""


def conflict_details(conflict, *, can_restore=False):
    lines = []
    for e in conflict["heads"]:
        lines.append(f"{e['origin']}  ·  {e['operator'] or '自动测量'}  ·  {e['verdict']}  ·  {e['event_id'][:16]}")
        if e.get("tested_at"):
            lines.append(f"实测时间 {e['tested_at']}")
        if e.get("observed_at"):
            lines.append(f"原记录时间 {e['observed_at']}")
        if e.get("needs_summary"):
            lines.append("缺少实测摘要，可点「取回摘要」重试。" if can_restore else "实测摘要未取回，请联系原工位核对。")
        if e.get("notes"):
            lines.append(f"备注　{e['notes']}")
        if e.get("actual_result"):
            lines.append(e["actual_result"])
    return "\n".join(lines)


def _label(value, name="cardHint"):
    widget = QLabel(str(value))
    widget.setObjectName(name)
    widget.setWordWrap(True)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


REPORTS = {"PENDING": "排队中", "QUEUED": "排队中", "RENDERED": "可下载", "FAILED": "生成失败"}
DELIVERIES = {"WAITING_REPORT": "等待报告", "QUEUED": "待发送", "SENDING": "发送中",
              "SENT": "已发送", "FAILED": "发送失败", "UNCONFIGURED": "未配置"}
EVIDENCE = {"RECEIVING": "接收中", "VALIDATING": "校验中", "READY": "已核验", "FAILED": "校验失败"}
ARCHIVES = {"APPROVED": "已批准", "PENDING": "待审核", "REJECTED": "已驳回", "SUPERSEDED": "已被取代"}


def archive_label(item):
    status = {"evidence_uploading": "证据待补传", "evidence_ready": "证据已核验",
              "failed": "提交失败", "uploading": "提交中", "queued": "已排队"}.get(item["status"])
    state = status or ("证据待核对" if item.get("trace_sha256") else "无追溯清单")
    return f"{item['source_id']}  ·  {item['submitted_at'][:19]}  ·  CSV {item['csv_sha256'][:12]}  ·  {state}"


def wireless_review_text(review):
    if not review or review["scope"] == "empty":
        return ""
    latest = review.get("latest", {})
    details = "，".join(f"{code} {n} 条" + (f" · 最新{latest[code]}" if code in latest else "")
                       for code, n in review["counts"].items())
    if review["summaries"]:
        details += f"（含机器人摘要 {review['summaries']} 条）"
    note = {"identity": "机器人身份待核对", "cycle": "轮次待核对", "image": "镜像不适用或待核对",
            "matched": "已核对当前镜像", "pending": "待平台核对镜像", "invalid": "记录校验异常"}[review["scope"]]
    if not review["enabled"]:
        note += "。平台未声明支持无线历史关联，正式报告可能仍显示未关联"
    return f"无线专项 · {details}。{note}。"


def delivery_text(receipt, basis=None, wireless=None, backup=None):
    if not receipt:
        return "本轮未提交  ·  尚无报告"
    changed = basis and receipt.get("basis_digest") and receipt["basis_digest"] != basis
    title = "上次提交后有新记录" if changed else "最近提交"
    report = REPORTS.get(receipt.get("report_state"), "待查询")
    sent = DELIVERIES.get((receipt.get("notification") or {}).get("state"), "待查询")
    text = f"{title} r{receipt.get('revision', '?')}  ·  PDF {report}  ·  飞书 {sent}"
    if receipt.get("tester_name") and receipt.get("report_uploader"):
        text += f"  ·  测试人 {receipt['tester_name']}  ·  提交人 {receipt['report_uploader']}"
    if "archive_id" in receipt:
        if receipt.get("archive_id"):
            status = ARCHIVES.get(receipt.get("archive_status"), "待查询")
            detail = EVIDENCE.get(receipt.get("evidence_state"), "未确认")
            if receipt.get("bundle_bytes"):
                detail += f" {receipt.get('received_bytes', 0)}/{receipt['bundle_bytes']} 字节"
            text += f"  ·  质检 {status}  ·  证据 {detail}"
        else:
            text += "  ·  未关联质检归档"
    head = receipt.get("head_summary")
    if isinstance(head, dict) and head.get("schema") in (1, 2):
        text += f"  ·  SYS-016 交互头 {head.get('status', '待核对')}"
    if backup and backup.get("head_review") and backup.get("complete"):
        if not isinstance(head, dict) or receipt.get("backup_fingerprint") != backup.get("fingerprint"):
            text += "  ·  当前交互头或机身原件与已提交版本不同，请核对"
    if (wireless and receipt.get("wireless_digest") and receipt["wireless_digest"] != wireless["digest"]):
        return text + "  ·  当前无线记录与已提交版本不同，请核对"
    links = receipt.get("wireless_links")
    if isinstance(links, dict):
        for code in ("SYS-014", "SYS-015"):
            link = links.get(code)
            if isinstance(link, dict):
                result = f"未关联（{link['reason']}）" if link.get("reason") else link.get("verdict", "待核对")
                text += f"  ·  {code} {result}"
    return text


class SerialReviewDialog(QDialog):
    def __init__(self, check, parent=None):
        super().__init__(parent)
        self.setWindowTitle("核对整机编号和铭牌")
        self.setMinimumWidth(540)
        self.check = check
        layout = QVBoxLayout(self)
        layout.addWidget(_label(f"机器人 {check['robot']}  ·  第 1 轮", "cardTitle"))
        layout.addWidget(_label(f"正式 SN　{check['primary']}　平台 {check['count']} 条\n"
                                f"原编号　{check['source']}　工位事件 {check['local']} 条，"
                                f"机器人事件 {check['device']} 条，旧摘要 {check.get('legacy', 0)} 条，"
                                f"无线 {check['wireless']} 条"))
        changes = [label for key, label in (
            ("hw_changed", "主控指纹与平台不同"),
            ("os_changed", "系统实例与平台不同"),
            ("header_changed", "机器人存档标识与当前实机不同"),
        ) if check.get(key)]
        status = "，".join(changes) if changes else "主控和系统标识与平台匹配"
        layout.addWidget(_label(status + "。请现场核对整机编号和实物铭牌。"
                                "确认后会更正机器人登记，合并本机、机器人和平台记录。"
                                "保留原件，按最新实测判定，不自动提交报告。"))
        self.change = QComboBox() if check.get("hw_changed") else None
        if self.change is not None:
            self.change.addItem("请选择核实后的主控变化情况", None)
            self.change.addItem("同一台整机，原主控指纹变化", "fingerprint_changed")
            self.change.addItem("同一台整机，已更换主控", "controller_replaced")
            layout.addWidget(self.change)
            self.change.currentIndexChanged.connect(self._update)
        if changes:
            layout.addWidget(_label("若无法确认同机，请取消。仅确认镜像版本升高后才需补测 SYS-001 和 SYS-004。"))
        self.nameplate = QLineEdit()
        self.nameplate.setPlaceholderText("请按机身铭牌输入完整正式 SN")
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("请填写更正原因和同机核对依据")
        self.reason.setMaxLength(400)
        self.confirm = QCheckBox("已核对同一整机、铭牌及上述标识变化，同意更新登记并合并"
                                 if changes else "已核对为同一台整机，只更正过编号，同意合并")
        for control in (self.nameplate, self.reason, self.confirm):
            layout.addWidget(control)
        buttons = QDialogButtonBox()
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole).setDefault(True)
        self.proceed = buttons.addButton("更正并合并", QDialogButtonBox.ButtonRole.AcceptRole)
        self.proceed.setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self.nameplate.textChanged.connect(self._update)
        self.reason.textChanged.connect(self._update)
        self.confirm.toggled.connect(self._update)
        self._update()

    def _update(self):
        self.proceed.setEnabled(self.nameplate.text().strip() == self.check["primary"]
                                and (self.change is None or bool(self.change.currentData()))
                                and self.confirm.isChecked() and len(self.reason.text().strip()) >= 2)

    def confirmation(self):
        return dict(token=self.check["token"], mode="sn_correction", nameplate=self.nameplate.text().strip(),
                    identity_change=self.change.currentData() if self.change is not None else
                    ("os_reimaged" if self.check.get("os_changed") else None),
                    archive_checked=self.confirm.isChecked(),
                    reason=self.reason.text().strip())


class ControllerReviewDialog(QDialog):
    def __init__(self, check, parent=None):
        super().__init__(parent)
        self.setWindowTitle("核对主控变更")
        self.setMinimumWidth(520)
        self.token = check["token"]
        layout = QVBoxLayout(self)
        layout.addWidget(_label("主控指纹已变化，请核对整机铭牌", "cardTitle"))
        layout.addWidget(_label(f"机器人 {check['robot']}　整机 SN {check['sn']}\n"
                                f"第 {check['cycle'].rsplit('#', 1)[-1]} 轮　平台台账 {check['count']} 条\n"
                                f"原指纹 {check['old'][:12]}…　当前 {check['new'][:12]}…　"
                                + ("系统实例已变化" if check["os_changed"] else "系统实例未变")))
        layout.addWidget(_label("确认后会登记身份变更并双向合并记录。原件和历史报告保留。"
                                "仅确认镜像版本升高后才需补测 SYS-001 基础自检和 SYS-004 电机参数。"))
        self.mode = QComboBox()
        self.mode.addItem("请选择核对结果", None)
        self.mode.addItem("同一台整机，主控未更换", "fingerprint_changed")
        self.mode.addItem("同一台整机，已更换主控", "controller_replaced")
        layout.addWidget(self.mode)
        self.reason = QLineEdit()
        self.reason.setMaxLength(400)
        self.reason.setPlaceholderText("填写核对依据或更换记录（必填）")
        layout.addWidget(self.reason)
        self.confirm = QCheckBox("已核对铭牌、SN 和机器人编号，确认是同一台整机")
        self.review = QCheckBox("已核对更换主控影响的测试项目，并在说明中记录")
        layout.addWidget(self.confirm)
        layout.addWidget(self.review)
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("取消并核对", QDialogButtonBox.ButtonRole.RejectRole)
        cancel.setDefault(True)
        self.proceed = buttons.addButton("确认同一台并同步", QDialogButtonBox.ButtonRole.AcceptRole)
        self.proceed.setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self.mode.currentIndexChanged.connect(self._update)
        self.reason.textChanged.connect(self._update)
        self.confirm.toggled.connect(self._update)
        self.review.toggled.connect(self._update)
        self._update()

    def _update(self):
        replacement = self.mode.currentData() == "controller_replaced"
        self.review.setVisible(replacement)
        self.proceed.setEnabled(bool(self.mode.currentData() and self.confirm.isChecked()
                                     and len(self.reason.text().strip()) >= 2
                                     and (not replacement or self.review.isChecked())))

    def confirmation(self):
        return dict(token=self.token, mode=self.mode.currentData(), reason=self.reason.text().strip())


class LedgerDecisionDialog(QDialog):
    """Nothing is selected by default. Only existing evidence can be selected."""

    def __init__(self, ledger, parent=None):
        super().__init__(parent)
        self.setWindowTitle("核对台账冲突")
        self.resize(740, 520)
        layout = QVBoxLayout(self)
        offer = ledger["decision_review"]
        self.model = offer["model"]
        layout.addWidget(_label(f"{ledger['cycle_id']}  ·  {ledger.get('wireless_robot') or ''}  ·  "
                                f"{ledger['event_count']} 条记录", "cardTitle"))
        layout.addWidget(_label("确认后平台会保存判定依据，保留原记录，再同步一次。提交报告仍需单独确认。"))
        self.fields = {}
        if offer["needs_model"]:
            counts = offer["counts"]
            layout.addWidget(_label(f"历史记录含 24 轴 {counts['24轴']} 条、28 轴 {counts['28轴']} 条。"
                                    f"当前有效记录与本机均为 {self.model}。请核对实物，若不一致请返回。"))
            self.axis = QComboBox()
            self.axis.addItem("请选择实际机型")
            self.axis.addItem(f"已核实本机为 {self.model}", self.model)
            self.axis.setAccessibleName("实际机型")
            self.axis.currentIndexChanged.connect(self._update)
            layout.addWidget(self.axis)
        else:
            self.axis = None
        if offer["choices"]:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            items = QWidget()
            column = QVBoxLayout(items)
            scroll.setWidget(items)
            layout.addWidget(scroll, 1)
            conflicts = {c["row_key"]: c for c in ledger["conflicts"]}
            for key, ids in offer["choices"].items():
                item = conflicts[key]
                column.addWidget(_label(f"{key}  ·  {item['reason']}", "cardTitle"))
                details = QPlainTextEdit()
                details.setReadOnly(True)
                details.setPlainText(conflict_details(item))
                details.setMinimumHeight(140)
                column.addWidget(details)
                field = QComboBox()
                field.setAccessibleName(key)
                field.addItem("请选择本次应采用的记录")
                for e in item["heads"]:
                    if e["event_id"] in ids:
                        field.addItem(f"{e['verdict']}  ·  工位 {e['origin']}  ·  {e['event_id'][:16]}", e["event_id"])
                self.fields[key] = field
                field.currentIndexChanged.connect(self._update)
                column.addWidget(field)
        self.reason = QLineEdit()
        self.reason.setMaxLength(400)
        self.reason.setPlaceholderText("填写判定依据，至少 2 个字")
        self.reason.setAccessibleName("判定依据")
        self.reason.textChanged.connect(self._update)
        layout.addWidget(self.reason)
        buttons = QDialogButtonBox()
        back = buttons.addButton("返回核对", QDialogButtonBox.ButtonRole.RejectRole)
        self.proceed = buttons.addButton("保存判定并继续同步", QDialogButtonBox.ButtonRole.AcceptRole)
        self.proceed.setAutoDefault(False)
        back.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._update()

    def _update(self):
        self.proceed.setEnabled(len(self.reason.text().strip()) >= 2
            and (self.axis is None or self.axis.currentData() == self.model)
            and all(field.currentData() for field in self.fields.values()))

    def decision(self):
        return dict(model=self.model, reason=self.reason.text().strip(),
                    choices={k: f.currentData() for k, f in self.fields.items()})


class LedgerReminderDialog(QDialog):
    """Remind the executor of every pending item; generating anyway needs each item ticked."""

    def __init__(self, ledger, parent=None):
        super().__init__(parent)
        self.setWindowTitle("核对并提交整机报告")
        self.setModal(True)
        self.setMinimumWidth(560)
        pending = ledger["readiness"]["pending"]
        layout = QVBoxLayout(self)
        layout.addWidget(_label(f"{ledger['cycle_id']}  ·  {ledger.get('model') or '机型未登记'}  ·  "
                                f"{ledger['event_count']} 条记录  ·  {(ledger.get('basis_digest') or '')[:12]}"))
        layout.addWidget(_label("确认后，平台将归档 CSV 和证据、提交质检、生成 PDF 并发送飞书。"
                                "各项目保留原测试人员。后续复测需重新提交。"))
        head_notice = head_backup_notice(ledger.get("backup") or {})
        if head_notice:
            scope = ("机身与专项结论分别展示。" if ledger["backup"].get("head_review")
                     else "本次整机报告结论仅覆盖机身项目。")
            layout.addWidget(_label(head_notice + scope, "cardTitle"))
        if message := wireless_review_text(ledger.get("wireless_review")):
            layout.addWidget(_label(message))
        if head := ledger.get("head_gate"):
            layout.addWidget(_label("28轴＋交互头 · 整机 " + head["status"] + "\n"
                                    + " · ".join(f"{k} {v}" for k, v in head["items"].items())))
        self.tester = QLineEdit()
        self.uploader = QLineEdit()
        for field, title in ((self.tester, "实际测试人"), (self.uploader, "报告提交人")):
            line = QHBoxLayout()
            line.addWidget(QLabel(title))
            field.setAccessibleName(title)
            field.setPlaceholderText("必填，请输入中文姓名")
            line.addWidget(field)
            layout.addLayout(line)
            field.textChanged.connect(self._update)
        self.checks = {}
        if pending:
            layout.addWidget(_label(f"SN {ledger['sn']} 还有 {len(pending)} 个适用项目未通过或未测试：", "cardTitle"))
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setMinimumHeight(112)
            scroll.setMaximumHeight(280)
            options = QWidget()
            choices = QVBoxLayout(options)
            scroll.setWidget(options)
            layout.addWidget(scroll, 1)
            for item in pending:
                check = QCheckBox(f"{item['row_key']} {item['name']}（台账结论：{item['verdict']}）")
                check.toggled.connect(self._update)
                self.checks[item["row_key"]] = check
                choices.addWidget(check)
            layout.addWidget(_label("报告会分别列出未测试、需复测和待复核项目。"
                                    "逐项核对后勾选。不适用项目仍单独标明。"))
        else:
            scope = "机身" if head_notice else ""
            layout.addWidget(_label(f"SN {ledger['sn']} {scope}全部适用项目已通过。", "cardTitle"))
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("说明（可选，例如待测试项目的原因）")
        self.note.setMaximumHeight(72)
        layout.addWidget(self.note)
        buttons = QDialogButtonBox()
        self.back = buttons.addButton("返回复测" if pending else "返回", QDialogButtonBox.ButtonRole.RejectRole)
        self.proceed = buttons.addButton("带未通过项提交整机报告" if pending else "确认提交整机报告",
                                         QDialogButtonBox.ButtonRole.AcceptRole)
        self.back.setDefault(True)
        self.back.setAutoDefault(True)
        self.proceed.setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self._update()

    def _update(self, *_args):
        named = all(valid_report_uploader(f.text()) for f in (self.tester, self.uploader))
        self.proceed.setEnabled(named and all(check.isChecked() for check in self.checks.values()))
        self.proceed.setToolTip("" if named else "请分别填写真实中文姓名。测试人和提交人可以相同。")

    def acknowledged(self):
        return sorted(self.checks)

    def note_text(self):
        return self.note.toPlainText().strip()[:1000]


class LedgerPanel(QWidget):
    """Owned by the platform window; every network action goes through its ``request``."""

    def __init__(self, request, current_sn, parent=None, *, ask=None):
        super().__init__(parent)
        self._request = request
        self.before_sync = None
        self._current_sn = current_sn
        self._ask = ask or (lambda ledger: self._ask_dialog(ledger))
        self.submission_draft = None
        self.ledger = None
        self._rows = []
        self._available = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_label("同步台账会保存本轮记录和原件。提交整机报告前请核对测试人和提交人。"))
        row = QHBoxLayout()
        self.sn = QLineEdit()
        self.sn.setAccessibleName("台账整机SN")
        self.sn.setPlaceholderText("整机 SN（默认当前样品）")
        self.history_report = None
        self.view_history = QPushButton("打开历史报告")
        self.view_history.clicked.connect(self.open_history)
        self.view_history.hide()
        self.recover = QPushButton("查找其他轮次…")
        self.recover.setToolTip("按机器人编号或整机 SN 查找已备份的原始日志、曲线、附件和历史记录。")
        self.recover.clicked.connect(self.find_backup)
        self.on_recovered = None
        self.sync_button = QPushButton("同步台账")
        self.sync_button.setObjectName("secondary")
        self.recover.setObjectName("secondary")
        self.sync_button.setToolTip("双向合并本轮实测、运动片段和原件。保留人工修改，冲突时提示核对，不提交报告。")
        self.sync_button.clicked.connect(self.sync)
        self.final_button = QPushButton("提交整机报告…")
        self.final_button.setObjectName("primary")
        self.final_button.clicked.connect(self.finish)
        row.addWidget(self.sn, 1)
        row.addWidget(self.sync_button)
        row.addWidget(self.recover)
        row.addWidget(self.final_button)
        layout.addLayout(row)
        self.status = _label("尚未同步")
        layout.addWidget(self.status)
        self.inspection = QPlainTextEdit()
        self.inspection.setReadOnly(True)
        self.inspection.setMaximumHeight(145)
        self.inspection.setAccessibleName("平台镜像与无线记录")
        self.inspection.hide()
        layout.addWidget(self.inspection)
        self.delivery = _label("")
        self.delivery.hide()
        layout.addWidget(self.delivery)
        tools = QHBoxLayout()
        self.needs_attention = QCheckBox("只看待处理")
        self.needs_attention.toggled.connect(self._filter)
        self.edit_result = QPushButton("返回修改所选项")
        self.edit_result.setObjectName("secondary")
        self.edit_result.hide()
        self.restore = QPushButton("取回摘要")
        self.restore.clicked.connect(self._restore)
        self.restore.hide()
        self.evidence = QPushButton("核对证据")
        self.evidence.clicked.connect(self._evidence)
        self.evidence.hide()
        tools.addWidget(self.needs_attention)
        tools.addWidget(self.view_history)
        tools.addStretch(1)
        tools.addWidget(self.edit_result)
        tools.addWidget(self.restore)
        tools.addWidget(self.evidence)
        layout.addLayout(tools)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("整机测试台账")
        self.table.setHorizontalHeaderLabels(("项目", "台账结论", "报告显示", "说明"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.currentCellChanged.connect(self._detail)
        self.sn.textEdited.connect(lambda: self.clear_review(keep_sn=True))
        layout.addWidget(self.table, 1)
        self.details = QPlainTextEdit()
        self.details.setAccessibleName("选中项目的测量依据")
        self.details.setReadOnly(True)
        self.details.setMaximumHeight(150)
        self.details.setPlaceholderText("选择项目查看测量摘要、来源工位及冲突依据。")
        layout.addWidget(self.details)

    def set_available(self, enabled):
        self._available = enabled
        for widget in (self.sn, self.sync_button, self.recover, self.final_button, self.restore, self.evidence, self.edit_result):
            widget.setEnabled(enabled)

    def selected_sn(self):
        value = self.sn.text().strip() or (self._current_sn() or "").strip()
        if value and not self.sn.text().strip():
            self.sn.setText(value)
        return value

    def open_history(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        if self.history_report:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.history_report))

    def find_backup(self):
        term, ok = QInputDialog.getText(self, "取回整机记录", "机器人编号或整机 SN", text=self.selected_sn())
        if ok and term.strip():
            self._request("ledger_find", {"term": term.strip()}, self.choose_backup)

    def choose_backup(self, result):
        rows = result["items"]
        if not rows:
            self.status.setText("未找到对应轮次，请核对编号或在原工位同步。")
            return
        options = [f"{r['sn']} · {r.get('robot_id') or '编号未登记'} · 第 {r['n']} 轮 · "
                   f"{STATES.get(r['state'], r['state'])} · {r['backups']} 份备份" for r in rows]
        label, ok = QInputDialog.getItem(self, "取回整机记录", "选择 SN 和轮次。已关闭轮次单独查看，保留本机已有结论。", options, 0, False)
        if not ok:
            self.status.setText("已取消取回记录。")
            return
        row = rows[options.index(label)]
        if not row["backups"]:
            self.status.setText("本轮仅有台账摘要，请在原测试电脑同步原件。")
            return
        self.status.setText(f"正在取回 {row['sn']} 第 {row['n']} 轮的原件…")
        self._request("ledger_recover", {"sn":row["sn"],"n":row["n"]}, self.recovered)

    def recovered(self, value):
        result = value["ledger"]
        if "history_path" not in result:
            self.sn.setText(result["sn"])
            if self.on_recovered:
                self.on_recovered(result["sn"])
        self.show_ledger(value)
        self.status.setText(self.status.text()+f"\n已取回并校验 {result['recovered']} 份文件。"+
            ("已关闭轮次只读报告 " + result["history_report"] if result.get("history_report")
             else "请在本地记录查看实测和曲线，可继续测试。")+
            "".join("\n"+n for n in result.get("recovery_notes",[])))

    def sync(self):
        self._sync_for(self.show_ledger)

    def finish(self):
        self._sync_for(self._review)

    def _sync_for(self, done):
        self.resume_sync(lambda value: self._after_sync(value, done))

    def resume_sync(self, callback):
        sn = self.selected_sn()
        if not sn:
            self.status.setText("请先填写整机 SN。")
            return
        def start():
            if self.selected_sn() == sn and self._available:
                self.status.setText(f"正在同步 {sn}，请稍候…")
                self._request("ledger_sync", {"sn": sn}, callback)
        if self.before_sync:
            self.before_sync(sn, start)
        else:
            start()

    def show_issue(self, text):
        self.status.setText(text)
        if self.window().isVisible():
            box = QMessageBox(self.window())
            box.setWindowTitle("请核对本轮记录")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText(text)
            back = box.addButton("返回核对", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(back)
            sn = self.selected_sn()
            if sn:
                retry = box.addButton("重新同步", QMessageBox.ButtonRole.ActionRole)
                retry.clicked.connect(lambda: self.sync() if self.selected_sn() == sn and self._available else None)
            box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            box.open()

    def _after_sync(self, value, done):
        state = value.get("ledger") or {}
        offer = state.get("decision_review")
        if not offer:
            if state.get("model_unresolved"):
                self.show_ledger(value)
                self.show_issue("本轮机型未确定。请核对样品 SN、实际轴数、最新实测和原件后重新同步。")
                return
            if done == self.show_ledger and state.get("readiness", {}).get("hard_blockers"):
                self.show_ledger(value)
                self._show_blockers(state)
                return
            done(value)
            return
        self.show_ledger(value)
        if state.get("problems") or state.get("summary_issue") or state.get("upload_allowed") is False:
            self.show_issue(state.get("summary_issue") or "，".join(state["problems"]) or "请先升级后重新同步。")
            return
        if issue := submission_issue(state, state.get("backup"), final=False):
            self.show_issue(issue + "\n" + "\n".join((state.get("backup") or {}).get("missing", [])[:4]))
            return
        heads = {c["row_key"]: sorted(h["event_id"] for h in c["heads"] if not h["needs_summary"])
                 for c in state.get("conflicts", [])}
        if (state["unsent"] or not state.get("review_token") or state.get("model") != offer["model"]
                or state.get("selection_digest") != offer["selection_digest"]
                or any(heads.get(k) != ids for k, ids in offer["choices"].items())):
            self.show_issue("本机与平台候选项或机型不一致，请核对 SN、轴数并重新同步完整原件。")
            return
        dialog = LedgerDecisionDialog(state, self.window())
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not accepted:
            self.status.setText("未保存判定。原记录已保留，可再次点击同步核对。")
            return
        if self.ledger is not state or self.selected_sn() != state["sn"]:
            self.show_issue("样品或账号已变化，请重新同步。")
            return
        def confirmed(reply):
            current = reply.get("ledger") or {}
            if current.get("decision_review") or current.get("model_unresolved"):
                self.show_ledger(reply)
                self.show_issue("判定后仍有待核对的记录，请重新同步查看最新依据。")
                return
            done(reply)
        self._request("ledger_sync", {"sn": state["sn"], "review_token": state["review_token"],
                                     "ledger_decision": dialog.decision()}, confirmed)

    def _show_blockers(self, ledger):
        reasons = [f"{item['row_key']}  {item.get('reason') or '存在结论冲突'}"
                   for item in ledger["readiness"]["hard_blockers"]]
        for index, row in enumerate(self._rows):
            if row.get("conflict"):
                self.table.setCurrentCell(index, 0)
                break
        self.show_issue(f"待裁决 {len(reasons)} 项\n" + "\n".join(reasons)
                        + "\n请核对选中项目的实测时间、来源及原件，再同步。")

    def _review(self, value):
        self.show_ledger(value)
        ledger = self.ledger
        if ledger.get("upload_allowed") is False:
            self.show_issue("当前版本只允许读取台账，请先完成软件更新，再补传本机记录。")
            return
        if ledger.get("problems"):
            self.show_issue("，".join(ledger["problems"]))
            return
        if ledger["unsent"]:
            self.show_issue(f"仍有 {ledger['unsent']} 条记录未上传平台，请联网后重试。")
            return
        if ledger["cycle_state"] == "CLOSED":
            self.show_issue("该 SN 最近一轮测试已关闭；返修复测须由测试管理员在平台开启新轮次。")
            return
        if ledger["readiness"]["hard_blockers"]:
            self._show_blockers(ledger)
            return
        if not ledger.get("review_token"):
            self.show_issue("提交核对信息已失效，请重新同步台账。")
            return
        if issue := submission_issue(ledger, ledger.get("backup")):
            self.show_issue(issue)
            return
        decision = self._ask(ledger)
        if decision is None:
            self.status.setText("已返回，未生成报告。")
            return
        acknowledged, note, tester, uploader = decision
        if self.ledger is not ledger or self.selected_sn() != ledger["sn"]:
            self.status.setText("样品或账号已变化，请重新同步。")
            return
        payload = {"sn": ledger["sn"], "acknowledged_rows": acknowledged, "note": note,
                   "tester_name": tester, "report_uploader": uploader, "review_token": ledger["review_token"]}
        self.submission_draft = (self._draft_key(ledger), tester, uploader, note)
        self._request("ledger_final_submit", payload, self._submitted)

    @staticmethod
    def _draft_key(ledger):
        return tuple(ledger.get(k) for k in ("sn", "cycle_id", "identity_digest", "basis_digest", "selection_digest"))

    def _ask_dialog(self, ledger):
        dialog = LedgerReminderDialog(ledger, self)
        if self.submission_draft and self.submission_draft[0] == self._draft_key(ledger):
            _, tester, uploader, note = self.submission_draft
            dialog.tester.setText(tester)
            dialog.uploader.setText(uploader)
            dialog.note.setPlainText(note)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return None
        dialog.deleteLater()
        return (dialog.acknowledged(), dialog.note_text(),
                dialog.tester.text().strip(), dialog.uploader.text().strip())

    def _submitted(self, value):
        self.submission_draft = None
        receipt = value.get("receipt") or {}
        if value.get("ledger"):
            self.show_ledger(value)
        self.status.setText(f"已受理第 {receipt.get('revision', '?')} 版 · 整机结论 {receipt.get('overall', '')}。"
                            "同步台账可查询平台进度。")
        self.delivery.setText(delivery_text(receipt))
        self.delivery.show()

    def clear_review(self, *, keep_sn=False):
        self.ledger = None
        self.history_report = None
        self.view_history.hide()
        self._rows = []
        self.table.setRowCount(0)
        self.edit_result.hide()
        self.inspection.clear()
        self.inspection.hide()
        self.details.clear()
        self.status.setText("尚未同步")
        self.delivery.clear()
        self.delivery.hide()
        self.restore.hide()
        self.evidence.hide()
        if not keep_sn:
            self.sn.clear()

    def _restore(self):
        snapshot = self.ledger
        if not snapshot or not self._available:
            return

        def refreshed(value):
            if self.ledger is not snapshot:
                return
            self.show_ledger({"ledger": {**snapshot, **value["ledger"]}})
            self.status.setText(f"已核对并取回 {value['restored']} 条摘要。原始 CSV 和证据包需单独核对。")

        self._request("ledger_restore", {"sn": snapshot["sn"], "review_token": snapshot["review_token"]}, refreshed)

    def _evidence(self):
        snapshot = self.ledger
        if not snapshot or not self._available:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("本账号的结果归档和证据")
        layout = QVBoxLayout(dialog)
        layout.addWidget(_label(f"{snapshot['sn']}  ·  仅列本机当前账号最近 50 条有效任务。相同 SN 不代表已关联此报告。"))
        select = QComboBox()
        for item in snapshot["archives"]:
            select.addItem(archive_label(item), item)
        layout.addWidget(select)
        detail = _label("")
        detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(detail)
        buttons = QDialogButtonBox()
        retry = buttons.addButton("补传所选证据", QDialogButtonBox.ButtonRole.AcceptRole)
        close = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        close.setDefault(True)
        retry.setAutoDefault(False)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def selected():
            item = select.currentData() or {}
            retry.setEnabled(bool(item.get("archive_id") and item.get("status") == "evidence_uploading"
                                  and snapshot.get("upload_allowed", True)))
            detail.setText(f"归档编号  {item.get('archive_id') or '尚无回执'}\n"
                           f"CSV  {item.get('csv_sha256') or '—'}\n证据包  {item.get('evidence_sha256') or '—'}\n"
                           f"最近错误  {item.get('last_error') or '无'}")

        select.currentIndexChanged.connect(selected)
        selected()
        if (dialog.exec() != QDialog.DialogCode.Accepted or not retry.isEnabled()
                or self.ledger is not snapshot or not self._available):
            return
        item = select.currentData()
        payload = {"sn": snapshot["sn"], "archive_id": item["archive_id"], "csv_sha256": item["csv_sha256"]}

        def finished(result):
            if self.ledger is snapshot:
                self.status.setText(result.get("message") or "证据包已核验。请同步台账，刷新归档状态。")

        self._request("retry_evidence", payload, finished)

    def _filter(self):
        attention = self.needs_attention.isChecked()
        for index, row in enumerate(self._rows):
            hidden = (attention and row["display"] in ("通过", "通过（不适用）")
                      and not row.get("conflict") and not row.get("history_difference"))
            self.table.setRowHidden(index, hidden)
        visible = next((index for index in range(len(self._rows)) if not self.table.isRowHidden(index)), -1)
        if visible >= 0:
            self.table.setCurrentCell(visible, 0)
            self._detail(visible)
        else:
            self.details.setPlainText("没有符合当前筛选条件的项目。")

    def _detail(self, index, *_):
        if index < 0 or index >= len(self._rows):
            self.details.clear()
            return
        line = self._rows[index]
        detail = [f"{line['row_key']}  ·  {line['name']}"]
        if difference := line.get("history_difference"):
            detail.extend((
                "待核对 · " + "、".join(difference["changes"]),
                "本机保留    " + difference["local"],
                "取回后预计  " + difference["incoming"],
                "请对照原工位记录。确有更正时，点击“返回修改所选项”核对后再同步。",
            ))
        if line.get("conflict"):
            detail.append(conflict_details(line["conflict"], can_restore=not self.restore.isHidden()))
        elif line.get("head"):
            detail.append(f"来源 {line.get('source_station') or '—'}  ·  事件 {line['head'][:16]}")
            if line.get("actual_result"):
                detail.append(line["actual_result"])
            elif line.get("summary_hash") and not line.get("has_summary"):
                detail.append("仅有结论和哈希，可取回已保存的测量摘要。")
            else:
                detail.append("当前记录没有可显示的实测文本。")
        else:
            detail.append("本轮无适用的测量记录。")
        self.details.setPlainText("\n".join(detail))

    def show_ledger(self, value):
        ledger = value.get("ledger") or {}
        if not ledger:
            return
        from .inspection import describe
        from .wifi_results import outcome
        self.ledger = ledger
        self.history_report = ledger.get("history_report")
        self.view_history.setVisible(bool(self.history_report))
        lines = []
        seen = set()
        for item in ledger.get("inspections", []):
            if item.get("sn", ledger["sn"]) != ledger["sn"]:
                continue
            lines.append(f"{item['submitted_at']} · {item['robot_id']} · {item['source_id']} · "
                         f"{item.get('factory') or '镜像未识别'} / {item.get('uuid') or '无 UUID'} · {item['state']}")
            for record in item["measurements"]:
                if record["measurement_id"] in seen:
                    continue
                seen.add(record["measurement_id"])
                lines.append(f"{record['code']} · {record['saved']} · {outcome(record)} · {describe(record)}")
        self.inspection.setPlainText("平台归档历史（只读，已取回原件见本机结果）\n" + "\n".join(lines))
        self.inspection.setVisible(bool(lines))
        robot = (ledger.get("last_sync") or {}).get("robot") or {}
        parts = [ledger["cycle_id"], ledger.get("model") or "机型待核对",
                 STATES.get(ledger["cycle_state"], ledger["cycle_state"]),
                 f"{ledger['event_count']} 条记录", f"未上传 {ledger['unsent']} 条"]
        applicable = [r for r in ledger["rows"] if r["applicable"]]
        passed = sum(r.get("display", r["original"]) == "通过" for r in applicable)
        parts.append(f"适用项目通过 {passed}/{len(applicable)}")
        if ledger.get("conflicts"):
            parts.append(f"待裁决 {len(ledger['conflicts'])} 项（含子项）")
        if ledger.get("missing_summaries"):
            parts.append(f"{ledger['missing_summaries']} 条已有结论，实测摘要未取回")
        if robot:
            parts.append(ROBOT_STATES.get(robot.get("state"), robot.get("state", "")))
        if review := ledger.get("head_gate"):
            parts.append("带交互头整机 " + review["status"])
        problems = list(ledger.get("problems") or ())
        if ledger.get("recovered"):
            restored = "历史待核对" if ledger.get("recovery_notes") else "历史恢复完成"
            parts.append(f"{restored}，已校验 {ledger['recovered']} 份文件")
        if move := ledger.get("transfer"):
            parts.append(f"本次拉取台账 {move['pulled']} 条，上传 {move['uploaded']} 条，本机新增运动片段 {move['segments']} 段")
        if ledger.get("reimage_notice"):
            parts.append(ledger["reimage_notice"])
        if ledger.get("summary_issue"):
            problems.append(ledger["summary_issue"])
        backup = ledger.get("backup")
        if backup:
            counts = backup.get("counts", {})
            result_state = "有待传" if ledger["unsent"] else "已上传，仍需裁决" if ledger.get("conflicts") else "已同步"
            coverage = ("本机本轮已有数据已备份" if backup["complete"] else
                        "平台已接收可读原件，待补全" if backup.get("fingerprint") else "未完整备份，请重试同步")
            if backup["complete"] and backup.get("head_scope") == "workstation":
                coverage = "本轮机身原件已备份"
            problems.append("测试结果" + result_state +
                f" · 原始日志 {counts.get('segment',0)} 份 · 曲线 {counts.get('chart',0)} 份 · 附件 {counts.get('attachment',0)} 份" +
                " · " + coverage)
            if notice := head_backup_notice(backup):
                problems.append(notice)
            if not backup.get("observer"):
                problems.append("未连接当前样品的采集端，仅核对本机；机器人上未取回的日志不在本次备份范围内。")
            problems.extend(backup["missing"])
        if robot.get("message"):
            problems.append(robot["message"])
        self.status.setText("  ·  ".join(parts) + ("\n" + "\n".join(problems) if problems else ""))
        message = delivery_text(ledger.get("last_receipt"), ledger.get("basis_digest"), ledger.get("wireless_review"), backup)
        missing = sum(1 for row in ledger.get("archives", []) if row["status"] == "evidence_uploading")
        if missing:
            message += f"  ·  本账号 {missing} 份证据待补传"
        self.delivery.setText(message)
        self.delivery.show()
        self.restore.setVisible(bool(ledger.get("missing_summaries") and ledger.get("review_contract") == 1
                                     and ledger.get("review_token")))
        self.evidence.setVisible(bool(ledger.get("archives")))
        warnings = {item["row_key"]: item["warning"] for item in ledger.get("warnings", ())}
        conflicts = {item["row_key"]: item for item in ledger.get("conflicts", [])}
        differences = ledger.get("history_differences") or {}
        self._rows = [dict(r) for r in ledger["rows"]]
        self.edit_result.setVisible(bool(self._rows and ledger["cycle_state"] != "CLOSED" and "history_path" not in ledger))
        listed = {r["row_key"] for r in self._rows}
        self._rows.extend({"row_key": key, "name": "子项核对", "original": "冲突", "display": "待裁决", "applicable": True}
                          for key in conflicts if key not in listed)
        self._rows.extend({"row_key": key, "name": "原件核对", "original": "待核对", "display": "待核对",
                           "applicable": True} for key in differences if key not in listed and key not in conflicts)
        self.table.setRowCount(len(self._rows))
        for index, line in enumerate(self._rows):
            conflict = conflicts.get(line["row_key"])
            line["conflict"] = conflict
            line["history_difference"] = difference = differences.get(line["row_key"])
            note = conflict["reason"] if conflict else warnings.get(line["row_key"], "")
            if difference:
                note = "待核对 · " + "、".join(difference["changes"]) + (f" · {note}" if note else "")
            if not line["applicable"]:
                note = note or "该机型不适用"
            if line.get("summary_hash") and not line.get("has_summary"):
                note = note or "摘要待取回"
            if not note and line.get("tested_at") and line.get("result_count", 0) > 1:
                stamp = datetime.fromisoformat(line["tested_at"]).astimezone()
                note = f"按最新实测结果 · {stamp:%Y-%m-%d %H:%M:%S %z} · {line['source_station']}"
            for column, content in enumerate((f"{line['row_key']} {line['name']}", line["original"],
                                              line["display"], note)):
                cell = QTableWidgetItem(content)
                cell.setToolTip(content)
                self.table.setItem(index, column, cell)
        self._filter()
        if differences and not conflicts:
            index = next(i for i, row in enumerate(self._rows) if row.get("history_difference"))
            self.table.setCurrentCell(index, 0)
            self._detail(index)
