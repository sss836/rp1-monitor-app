"""Projection tests use only synthetic records, no radio or sockets."""
from rp1_monitor.inspection import describe, measurement


def test_allowlisted_projection():
    record = measurement(dict(saved="2026-12-17T00:00:00+00:00", code="SYS-014", status="有丢包",
                              restored=True, dhcp_ms=72, sta={"ssid": "private", "signal_pct": 87},
                              error="private", up={"sent": 4, "received": 3, "mbps": 15, "addr": "private"}), "a" * 64)
    assert "private" not in str(record)
    assert record["signal_pct"] == 87
    assert "3/4" in describe(record) and "15 Mbit/s" in describe(record)
