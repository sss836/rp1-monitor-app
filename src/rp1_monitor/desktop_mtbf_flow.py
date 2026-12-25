"""Small follow-up form bound to one selected immutable segment."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)

from .mtbf_events import ACTIONS, parse_at


def follow(parent, row, kind, choices, submit):
    dialog = QDialog(parent)
    dialog.setWindowTitle(
        {"repair": "登记维修", "retest": "关联复测", "assign": "确认本段策略与动作"}[kind]
    )
    dialog.setMinimumWidth(530)
    layout = QVBoxLayout(dialog)
    header = QLabel(
        f"{row['robot_id']}   {row['sn']}   {row['segment_id'][:8]}\n{row['started_at']}"
    )
    header.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(header)
    form = QFormLayout()
    layout.addLayout(form)
    actor = QLineEdit()
    actor.setMaxLength(100)
    actor.setPlaceholderText("实际操作人")
    form.addRow("经办人", actor)
    action = QComboBox()
    policy = QLineEdit()
    note = QPlainTextEdit()
    tests = QComboBox()
    verdict = QComboBox()
    if kind == "assign":
        policy.setMaxLength(160)
        policy.setText(row.get("policy") or row.get("part", {}).get("policy", ""))
        policy.setPlaceholderText("策略名、版本或模型标识")
        form.addRow("策略", policy)
        for code, label in ACTIONS.items():
            action.addItem(label, code)
        action.setCurrentIndex(action.findData(row["action"]))
        form.addRow("实测动作", action)
    else:
        if kind == "retest":
            for r in reversed(choices):
                if (
                    r["segment_id"] != row["segment_id"]
                    and r["robot_id"] == row["robot_id"]
                    and parse_at(r["started_at"])
                    >= parse_at(row.get("retest_after", row["ended_at"]))
                ):
                    local = parse_at(r["started_at"]).astimezone().strftime("%m-%d %H:%M:%S")
                    tests.addItem(f"{local}   {ACTIONS[r['action']]}   {r['segment_id'][:8]}", r)
            tests.setPlaceholderText("请选择维修及上段结束后的实测段")
            tests.setCurrentIndex(-1)
            form.addRow("实测记录", tests)
            verdict.addItems(["复测不通过", "复测通过"])
            verdict.setCurrentIndex(-1)
            form.addRow("结论", verdict)
        note.setPlaceholderText(
            "请写明处理内容与更换部件" if kind == "repair" else "请写明验证内容与实测现象"
        )
        form.addRow("维修记录" if kind == "repair" else "复测记录", note)
    alert = QLabel()
    layout.addWidget(alert)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
    )
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)

    def save():
        data = {"note": note.toPlainText().strip()}
        if not actor.text().strip():
            return alert.setText("请填写经办人")
        if kind == "assign":
            data = {"policy": policy.text().strip(), "action": action.currentData()}
            if not all(data.values()):
                return alert.setText("请核对策略并选择本段实测动作")
        elif not 1 <= len(data["note"]) <= 2000:
            return alert.setText("记录需要 1 至 2000 字")
        elif kind == "retest":
            r = tests.currentData()
            if not r or verdict.currentIndex() < 0:
                return alert.setText("请选择复测记录和结论")
            data.update(
                test_id=r["segment_id"], test_end=r["end_event"], passed=verdict.currentIndex() == 1
            )
        if submit(kind, actor.text().strip(), data):
            dialog.accept()
        else:
            alert.setText("正在同步，请稍后保存")

    buttons.accepted.connect(save)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.open()
    return dialog


def statistics_label(view):
    stats = (view.get("workflow") or {}).get("statistics")
    if not stats:
        return "正式 MTBF 等待研发审核回执"
    status = "待审核"
    if stats["approved"]:
        status = f"MTBF {stats['mtbf']:.2f} h" if stats["mtbf"] is not None else "无有限估计"
    return (
        f"研发回执 {stats['revision']} · 有效 {stats['hours']:.2f} h · 独立故障 {stats['failures']} 次"
        f" · 待核 {stats['pending']} · {status}"
    )


def confirm_take(parent, task, rows, operator):
    from PySide6.QtWidgets import QHeaderView, QTableWidget, QTableWidgetItem

    by_id = {row["segment_id"]: row for row in rows}
    dialog = QDialog(parent)
    dialog.setWindowTitle("取出记录并确认各段策略")
    layout = QVBoxLayout(dialog)
    run = task["run"]
    prompt = QLabel(
        f"{run['robot_id']}  ·  {run['sn']}  ·  {run['plan_code']}\n"
        "请逐段核对实测策略和动作。原件核验后将确认结果写回机器人，结束本次续记。"
        "\n原件保留，后续工位默认只上传新段。"
    )
    prompt.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(prompt)
    actor = QLineEdit(operator or "")
    actor.setMaxLength(100)
    actor.setPlaceholderText("请填写测试人")
    form = QFormLayout()
    form.addRow("测试人", actor)
    layout.addLayout(form)
    grid = QTableWidget(len(task["ids"]), 3)
    grid.setHorizontalHeaderLabels(
        ["开始时间（本地） / 段号", "策略名或版本（请确认）", "实测动作"]
    )
    grid.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    grid.setColumnWidth(0, 260)
    grid.setColumnWidth(2, 170)
    grid.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    fields = {}
    for index, ident in enumerate(task["ids"]):
        row = by_id[ident]
        when = parse_at(row["started_at"]).astimezone().strftime("%m-%d %H:%M:%S")
        grid.setItem(index, 0, QTableWidgetItem(f"{when}   {ident[:8]}"))
        policy = QLineEdit(task["policies"][index])
        policy.setPlaceholderText("请填写本段实际策略")
        policy.setMaxLength(160)
        action = QComboBox()
        action.setPlaceholderText("请选择")
        for code, label in ACTIONS.items():
            action.addItem(label, code)
        action.setCurrentIndex(action.findData(row["action"]))
        grid.setCellWidget(index, 1, policy)
        grid.setCellWidget(index, 2, action)
        grid.setRowHeight(
            index, max(44, action.sizeHint().height() + 6, policy.sizeHint().height() + 6)
        )
        fields[ident] = (policy, action)
    layout.addWidget(grid)
    error = QLabel()
    layout.addWidget(error)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确认并取出")
    layout.addWidget(buttons)

    def check():
        if not actor.text().strip():
            actor.setFocus()
            return error.setText("请填写测试人")
        for i, (p, a) in enumerate(fields.values()):
            if not p.text().strip() or not a.currentData():
                grid.scrollToItem(grid.item(i, 0))
                (p if not p.text().strip() else a).setFocus()
                return error.setText(f"请核对第 {i + 1} 段的策略与实测动作")
        dialog.accept()

    buttons.accepted.connect(check)
    buttons.rejected.connect(dialog.reject)
    dialog.resize(840, 480)
    if dialog.exec() == QDialog.DialogCode.Accepted:
        return dict(
            actor=actor.text().strip(),
            choices={
                i: dict(policy=p.text().strip(), action=a.currentData())
                for i, (p, a) in fields.items()
            },
        )


def compare(parent, conflict, submit):
    dialog = QDialog(parent)
    dialog.setWindowTitle("核对同一段的两份登记")
    layout = QVBoxLayout(dialog)
    header = QLabel(
        f"{conflict['robot_id']}   {conflict['sn']}   {conflict['plan_code']}   {conflict['segment_id'][:8]}\n"
        "两份原始登记均保留。此次只决定采用哪份登记，其他运行段和原件继续上传。"
    )
    header.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(header)
    titles = {
        "report": "故障登记",
        "repair": "维修",
        "retest": "复测",
        "assign": "策略修正",
        "piece": "取出记录",
    }
    labels = {
        "action": "动作",
        "policy": "策略",
        "has_issue": "有问题",
        "phenomenon": "现象",
        "repair": "需要维修",
        "cause": "原因",
        "note": "记录",
        "log": "日志",
        "test_id": "复测段",
        "passed": "复测通过",
        "actor": "测试人",
        "ordinal": "段序",
    }

    def describe(item):
        fields = []
        for key, name in labels.items():
            if key in item:
                value = item[key]
                if key == "action":
                    value = ACTIONS.get(value, value)
                if isinstance(value, bool):
                    value = "是" if value else "否"
                fields.append(f"{name} {value}")
        return "  ·  ".join(fields)

    for side, caption in (("remote", "研发台账"), ("local", "本机登记")):
        layout.addWidget(QLabel(caption))
        preview = QPlainTextEdit()
        preview.setReadOnly(True)
        preview.setPlainText(
            "\n".join(
                f"{e['at']}   {e['actor']}  {titles[e['kind']]}\n{describe(e['data'])}"
                for e in conflict[side]
            )
        )
        layout.addWidget(preview)
    decision = QComboBox()
    decision.addItem("保留研发台账版本", "remote")
    decision.addItem("采用本机版本，替换台账中的当前结论", "local")
    if conflict["merge"]:
        decision.addItem("合并两份记录中的文字", "merge")
        preview = QPlainTextEdit(describe(conflict["merge"]))
        preview.setReadOnly(True)
        layout.addWidget(QLabel("合并预览"))
        layout.addWidget(preview)
    decision.setPlaceholderText("请选择处理方式")
    decision.setCurrentIndex(-1)
    layout.addWidget(decision)
    reason = QLineEdit()
    reason.setPlaceholderText("请填写处理依据")
    reason.setMaxLength(500)
    layout.addWidget(reason)
    alert = QLabel()
    layout.addWidget(alert)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
    )
    buttons.button(QDialogButtonBox.StandardButton.Save).setText("确认采用")
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("稍后处理")

    def save():
        if not reason.text().strip() or not decision.currentData():
            return alert.setText("请先选择处理方式并填写依据")
        if submit(decision.currentData(), reason.text().strip()):
            dialog.accept()
        else:
            alert.setText("请核对当前账号和待处理版本，同步后再试")

    buttons.accepted.connect(save)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.resize(740, 590)
    dialog.open()
    return dialog
