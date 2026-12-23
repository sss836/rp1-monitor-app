"""Projection tests use only synthetic records, no radio or sockets."""
import pytest

from rp1_monitor import ledger_sync
from rp1_monitor.inspection import describe, measurement


def test_allowlisted_projection():
    record = measurement(dict(saved="2026-12-17T00:00:00+00:00", code="SYS-014", status="有丢包",
                              restored=True, dhcp_ms=72, sta={"ssid": "private", "signal_pct": 87},
                              error="private", up={"sent": 4, "received": 3, "mbps": 15, "addr": "private"}), "a" * 64)
    assert "private" not in str(record)
    assert record["signal_pct"] == 87
    assert "3/4" in describe(record) and "15 Mbit/s" in describe(record)


def test_wireless_receipt_rejects_wrong_link_and_invented_results():
    row = dict(measurement_id="a" * 64, saved="2026-12-17T00:00:00Z", verdict="不通过")
    body = dict(wireless_records=[dict(origin="robot", record=dict(row, code="SYS-014", image={}))],
                wireless_digest="b" * 64)
    link = dict(row, origin="robot")
    links = {"SYS-014": link, "SYS-015": {"reason": "镜像不匹配"}}
    receipt = dict(wireless_digest=body["wireless_digest"], wireless_links=links)
    ledger_sync._check_wireless_receipt(receipt, body)
    for change in ({"wireless_digest": "c" * 64}, {"wireless_links": {}},
                   {"wireless_links": {**links, "SYS-014": dict(link, verdict="通过")}},
                   {"wireless_links": {**links, "SYS-015": dict(link, origin="archive")}},
                   {"wireless_links": {**links, "SYS-014": dict(link, measurement_id="d" * 64)}}):
        with pytest.raises(ledger_sync.LedgerSyncError, match="回执"):
            ledger_sync._check_wireless_receipt(dict(receipt, **change), body)
    newer = dict(row, code="SYS-014", image={}, measurement_id="e" * 64, verdict="已中断",
                 saved="2026-12-17T00:02:00Z")
    body["wireless_records"].insert(0, dict(origin="local", record=newer))
    with pytest.raises(ledger_sync.LedgerSyncError, match="回执"):
        ledger_sync._check_wireless_receipt(receipt, body)
