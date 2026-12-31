"""Ledger tab and reminder dialog with a synchronous fake request; no platform or robot access."""

import gc
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel  # noqa: E402

from rp1_monitor.desktop_ledger import LedgerPanel, LedgerReminderDialog, delivery_text  # noqa: E402


def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def release_ledger_widgets():
    # Destroy these top-level Qt objects while their Python callbacks are
    # still valid. Leaving cycles to interpreter shutdown can crash PySide.
    application = app()
    yield
    for widget in application.topLevelWidgets():
        if isinstance(widget, (LedgerPanel, LedgerReminderDialog)):
            widget.deleteLater()
    application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()


def ledger(pending=(), blockers=(), unsent=0, state="OPEN"):
    rows = [{"row_key": "SYS-001", "name": "基础自检", "applicable": True, "original": "通过", "display": "通过"},
            {"row_key": "SYS-007", "name": "远程急停", "applicable": True, "original": "不通过", "display": "需复测"},
            {"row_key": "SYS-011", "name": "UFO特技", "applicable": False, "original": "未测试",
             "display": "通过（不适用）"}]
    return {"ledger": {"sn": "RP1-0001", "cycle_id": "RP1-0001#1", "cycle_state": state, "event_count": 3,
                       "unified_submission_contract": 1, "backup_contract": 1, "review_contract": 1,
                       "backup": {"complete": True, "missing": [], "fingerprint": "a" * 64}, "review_token": "review",
                       "unsent": unsent, "overall_if_submitted": "部分功能待测试" if pending else "通过",
                       "readiness": {"pending": list(pending), "hard_blockers": list(blockers)},
                       "rows": rows, "warnings": [], "last_sync": {"robot": {"state": "synced"}}}}


PENDING = {"row_key": "SYS-007", "name": "远程急停", "verdict": "不通过"}


def test_reminder_defaults_to_retest_and_needs_every_item_acknowledged():
    app()
    dialog = LedgerReminderDialog(ledger([PENDING])["ledger"])
    assert dialog.back.text() == "返回复测" and dialog.back.isDefault()
    assert not dialog.proceed.isEnabled()
    dialog.checks["SYS-007"].setChecked(True)
    assert not dialog.proceed.isEnabled()
    dialog.tester.setText("张三")
    dialog.uploader.setText("管理员")
    assert not dialog.proceed.isEnabled()
    dialog.uploader.setText("李四")
    assert dialog.proceed.isEnabled() and dialog.acknowledged() == ["SYS-007"]
    texts = " ".join(label.text() for label in dialog.findChildren(type(dialog.checks["SYS-007"])))
    assert "不通过" in texts  # the executor sees the original verdict; the report does not
    clean = LedgerReminderDialog(ledger()["ledger"])
    assert not clean.proceed.isEnabled()
    clean.tester.setText("张三")
    clean.uploader.setText("张三")
    assert clean.proceed.isEnabled() and clean.acknowledged() == []
    assert clean.findChild(QDialogButtonBox) is not None


@pytest.mark.parametrize("scope", ["workstation", "platform", None])
def test_head_backup_scope_in_panel_and_submission_review(scope):
    data = ledger()
    data["ledger"]["backup"]["head_scope"] = scope
    panel = LedgerPanel(lambda *args: None, lambda: "RP1-0001")
    panel.show_ledger(data)
    dialog = LedgerReminderDialog(data["ledger"])
    confirmation = " ".join(label.text() for label in dialog.findChildren(QLabel))
    for message in (confirmation, panel.status.text()):
        if scope == "workstation":
            assert "SYS-016" in message and "未上传平台" in message and "RK3588" in message
            assert "本机本轮已有数据已备份" not in message
        elif scope == "platform":
            assert "SYS-016 交互头原件已上传平台" in message
        else:
            assert "SYS-016" not in message
    assert ("仅覆盖机身项目" in confirmation) == bool(scope)
    assert not dialog.proceed.isEnabled()


def test_panel_submits_only_after_the_executor_decides():
    app()
    calls, replies, answers = [], {}, []

    def request(action, payload, callback):
        calls.append((action, payload))
        callback(replies[action])
        return True

    panel = LedgerPanel(request, lambda: "RP1-0001", ask=lambda value: answers.pop(0) if answers else None)
    replies["ledger_sync"] = ledger([PENDING])
    panel.sync()
    assert calls == [("ledger_sync", {"sn": "RP1-0001"})] and panel.sn.text() == "RP1-0001"
    assert panel.table.rowCount() == 3 and panel.table.item(1, 2).text() == "需复测"
    assert panel.table.item(2, 3).text() == "该机型不适用"

    panel.finish()  # executor chose to go back and retest
    assert [action for action, _ in calls] == ["ledger_sync", "ledger_sync"] and "未生成报告" in panel.status.text()

    answers.append((["SYS-007"], "急停接收器待更换", "张三", "李四"))
    replies["ledger_final_submit"] = {"receipt": {"revision": 1, "overall": "部分功能待测试"}}
    panel.finish()
    assert calls[-1] == ("ledger_final_submit", {"sn": "RP1-0001", "acknowledged_rows": ["SYS-007"],
                                                 "note": "急停接收器待更换", "review_token": "review",
                                                 "tester_name": "张三", "report_uploader": "李四"})
    assert "部分功能待测试" in panel.status.text()

    calls.clear()
    for blocked in (ledger(blockers=[{"row_key": "SYS-004"}]), ledger(unsent=2), ledger(state="CLOSED")):
        replies["ledger_sync"] = blocked
        answers.append(([], ""))
        panel.finish()
        assert [action for action, _ in calls] == ["ledger_sync"]
        calls.clear()
        answers.clear()


def test_review_token_filter_and_delivery_are_explicit():
    app()
    calls = []
    row = ledger([PENDING])["ledger"]
    row.update(review_token="opaque", review_contract=1, missing_summaries=1, basis_digest="a" * 64,
               last_receipt={"revision": 1, "report_state": "RENDERED", "notification": {"state": "FAILED"},
                             "archive_id": None, "basis_digest": "b" * 64},
               conflicts=[{"row_key": "SYS-001/RP003", "reason": "核对", "heads": [
                   {"origin": "PC-01", "event_id": "test", "operator": "", "verdict": "不通过",
                    "actual_result": "读数 1", "notes": "核对来源", "observed_at": "2026-01-01"}]}])

    def request(action, payload, callback):
        calls.append((action, payload))
        if action == "ledger_sync":
            callback({"ledger": row})

    panel = LedgerPanel(request, lambda: "RP1-0001", ask=lambda _: (["SYS-007"], "", "张三", "李四"))
    panel.finish()
    assert calls[-1][1]["review_token"] == "opaque"
    assert "PDF 可下载" in panel.delivery.text() and "飞书 发送失败" in panel.delivery.text()
    assert "未关联质检归档" in panel.delivery.text() and "有新记录" in panel.delivery.text()
    panel.needs_attention.setChecked(True)
    assert panel.table.isRowHidden(0) and not panel.table.isRowHidden(1)
    panel.table.setCurrentCell(3, 0)
    assert all(word in panel.details.toPlainText() for word in ("PC-01", "读数 1", "核对来源", "2026-01-01"))
    assert "适用项目通过 1/2" in panel.status.text()
    assert "待裁决 1 项" in panel.status.text()
    assert "1 条已有结论，实测摘要未取回" in panel.status.text()
    panel.clear_review()
    assert panel.table.rowCount() == 0 and not panel.details.toPlainText() and not panel.delivery.text()


def test_review_selects_conflicting_child_without_hiding_the_remaining_tests():
    app()
    calls = []
    blocker = {"row_key": "SYS-001/RP003", "reason": "核对"}
    value = ledger(blockers=[blocker])
    value["ledger"]["conflicts"] = [dict(blocker, heads=[
        dict(origin="PC-01", event_id="a", operator="", verdict="待复核", needs_summary=True),
        dict(origin="PC-02", event_id="b", operator="", verdict="通过", actual_result="记录"),
    ])]

    def request(action, payload, callback):
        calls.append(action)
        callback(value)

    panel = LedgerPanel(request, lambda: "RP1-0001")
    panel.finish()
    assert calls == ["ledger_sync"]
    assert not panel.table.isRowHidden(0)
    assert panel.table.currentRow() == 3
    assert "待裁决 1 项" in panel.status.text()
    assert "联系原工位" in panel.details.toPlainText()
    assert "PC-02" in panel.details.toPlainText()


def test_originals_select_round_and_restore_to_active_sample(monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    app()
    restored, calls = [], []

    def request(action, body, callback):
        calls.append((action, body))
        if action == "ledger_find":
            callback({"items": [dict(sn=sn, robot_id="16F-29", n=n, state="OPEN", backups=1)
                                for n, sn in ((1, "OTHER"), (2, "RP1-0001"))]})
        else:
            value = ledger()
            value["ledger"].update(recovered=6, cycle_id="RP1-0001#2", recovery_notes=["有一项待核对"])
            callback(value)

    panel = LedgerPanel(request, lambda: "")
    panel.on_recovered = restored.append
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: ("16F-29", True))
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a: (a[3][1], True))
    panel.recover.click()
    assert restored == ["RP1-0001"]
    assert calls == [("ledger_find", {"term": "16F-29"}), ("ledger_recover", {"sn": "RP1-0001", "n": 2})]
    assert "已取回并校验 6 份" in panel.status.text()
    assert "有一项待核对" in panel.status.text()
    value = ledger()
    value["ledger"]["backup"] = {"complete": False, "counts": {"chart": 2}, "missing": ["原始日志未封存"]}
    panel.show_ledger(value)
    assert "原始日志未封存" in panel.status.text() and "未完整备份" in panel.status.text()
    assert "曲线 2 份" in panel.status.text()

@pytest.mark.parametrize("change,reason", [
    ({"unified_submission_contract": None}, "升级"),
    ({"backup": {"complete": False, "missing": ["缺少原件"]}}, "原件"),
])
def test_unified_submission_requires_platform_and_complete_backup(change, reason):
    app()
    value = ledger()
    value["ledger"].update(change)
    calls = []

    def request(action, payload, callback):
        calls.append(action)
        callback(value)

    panel = LedgerPanel(request, lambda: "RP1-0001", ask=lambda _: pytest.fail("must stop before review"))
    panel.finish()
    assert calls == ["ledger_sync"]
    assert reason in panel.status.text()

def test_unified_receipt_distinguishes_review_rendering_and_delivery():
    text = delivery_text(dict(revision=2, archive_id="qa", archive_status="PENDING",
                              tester_name="张三", report_uploader="李四", evidence_state="READY",
                              notification={"state": "FAILED"}, report_state="RENDERED"))
    for label in ("质检 待审核", "PDF 可下载", "证据 已核验", "飞书 发送失败", "测试人 张三", "提交人 李四"):
        assert label in text


def test_formal_head_confirm_and_receipt_keep_one_mapping_result():
    data = ledger()
    state = data["ledger"]
    review = dict(schema=1, count=3, cycle_id=state["cycle_id"], mode="quick", status="需复测",
                  checks=dict(network="通过", quick="通过", gamepad="需复测"))
    state["backup"].update(head_scope="platform", head_review=review)
    panel = LedgerPanel(lambda *args: None, lambda: "RP1-0001")
    panel.show_ledger(data)
    dialog = LedgerReminderDialog(state)
    confirmation = " ".join(label.text() for label in dialog.findChildren(QLabel))
    for message in (confirmation, panel.status.text()):
        assert "正式 PDF" in message and message.count("手柄映射") == 1
        assert "手柄映射（快检） 需复测" in message and "仅覆盖机身" not in message
    assert "机身全部适用项目已通过" in confirmation
    receipt = dict(revision=3, head_summary=review, backup_fingerprint="a" * 64)
    assert "SYS-016 交互头 需复测" in delivery_text(receipt, backup=state["backup"])
    assert "请核对" not in delivery_text(receipt, backup=state["backup"])
    state["backup"].update(fingerprint="b" * 64)
    assert "原件与已提交版本不同" in delivery_text(receipt, backup=state["backup"])
    assert "SYS-016" not in delivery_text(dict(revision=1))
