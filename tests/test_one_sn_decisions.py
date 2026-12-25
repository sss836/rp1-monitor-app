"""Explicit operator action only. No live controllers or report requests."""
import pytest
from test_desktop_ledger import ledger,app
from rp1_monitor.desktop_ledger import LedgerDecisionDialog, LedgerPanel


def snapshot():
    value = ledger(blockers=[dict(row_key="SYS-007", reason="同一实测时间")])
    state = value["ledger"]
    heads = [dict(origin="PC-" + i, event_id=i * 64, operator="", verdict=v, needs_summary=False,
                  tested_at="2026-12-24T10:00:00.000001+00:00", actual_result="原始记录" + i)
             for i,v in (("a","通过"),("b","不通过"))]
    state.update(model="28轴", selection_digest="e" * 64,
                 conflicts=[dict(row_key="SYS-007", reason="核对", heads=heads)],
                 decision_review=dict(model="28轴",needs_model=True,counts={"24轴":53,"28轴":482},
                                      selection_digest="e" * 64, choices={"SYS-007":[h["event_id"] for h in heads]}))
    return value


def test_explicit_machine_and_row_choice():
    app()
    dialog = LedgerDecisionDialog(snapshot()["ledger"])
    assert not dialog.proceed.isEnabled()
    dialog.reason.setText("核对记录")
    dialog.axis.setCurrentIndex(1)
    assert not dialog.proceed.isEnabled()
    dialog.fields["SYS-007"].setCurrentIndex(2)
    assert dialog.proceed.isEnabled()
    assert dialog.decision() == dict(model="28轴", reason="核对记录", choices={"SYS-007":"b"*64})
    dialog.axis.setCurrentIndex(0)
    assert not dialog.proceed.isEnabled()
    dialog.deleteLater()


@pytest.mark.parametrize("mode", ["cancel", "sync", "submit", "changed", "missing", "tampered"])
def test_choice_is_separate_from_report(monkeypatch,mode):
    app()
    calls = []
    value = snapshot()
    if mode == "missing":
        value["ledger"]["backup"]["complete"] = False
    if mode == "tampered":
        value["ledger"]["selection_digest"] = "0"*64

    def request(action,payload,callback):
        calls.append((action,payload))
        if len(calls)==1:
            callback(value)
        elif len(calls)==2:
            new = ledger()
            new["ledger"]["review_token"] = "second"
            callback(new)

    panel = LedgerPanel(request,lambda:"RP1-0001",ask=lambda s: ([], "", "张三","李四"))
    def run(dialog):
        assert mode not in {"missing","tampered"}
        if mode == "cancel":
            return dialog.DialogCode.Rejected
        if mode == "changed":
            panel.sn.setText("OTHER")
        dialog.axis.setCurrentIndex(1)
        dialog.reason.setText("实物已核对")
        dialog.fields["SYS-007"].setCurrentIndex(1)
        return dialog.DialogCode.Accepted
    monkeypatch.setattr(LedgerDecisionDialog,"exec",run)
    if mode == "sync":
        panel.sync()
    else:
        panel.finish()
    assert calls[0] == ("ledger_sync", {"sn":"RP1-0001"})
    if mode in {"submit","sync"}:
        assert calls[1][0]=="ledger_sync" and calls[1][1]["review_token"]=="review"
        assert calls[1][1]["ledger_decision"]["choices"]=={"SYS-007":"a"*64}
        if mode=="submit":
            assert calls[2][0]=="ledger_final_submit" and calls[2][1]["review_token"]=="second"
        else:
            assert len(calls)==2
    else:
        assert len(calls)==1
    panel.deleteLater()


def test_retry_preserves_names_only_for_same_snapshot(monkeypatch):
    from rp1_monitor.desktop_ledger import LedgerReminderDialog
    from test_desktop_ledger import PENDING

    app()
    state = ledger(pending=[PENDING])["ledger"]
    state["basis_digest"] = "a"*64
    calls = []

    def request(action, payload, callback):
        calls.append(action)
        if action=="ledger_sync":
            callback(dict(ledger=state))
        # Simulate a missing POST acknowledgement.

    panel = LedgerPanel(request,lambda:state["sn"],ask=lambda s: (["SYS-007"],"核对","张三","李四"))
    panel.finish()
    assert calls == ["ledger_sync", "ledger_final_submit"]
    seen = []
    def inspect(dialog):
        seen.append((dialog.tester.text(), dialog.uploader.text(), dialog.note_text()))
        assert not dialog.proceed.isEnabled()
        assert not dialog.checks["SYS-007"].isChecked()
        return dialog.DialogCode.Rejected
    monkeypatch.setattr(LedgerReminderDialog, "exec", inspect)
    panel._ask_dialog(state)
    panel._ask_dialog(state | {"basis_digest":"b"*64})
    assert seen == [("张三","李四","核对"), ("","","")]
    assert len(calls)==2
    panel.deleteLater()
