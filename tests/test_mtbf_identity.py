"""No real transports. Exercise registrations, older layouts and mismatched robot replies."""

import json

import httpx
import pytest

from rp1_monitor import collector_runtime, ledger_sync, logging_setup, robot_result_sync
from rp1_monitor.mtbf_identity import resolve_robot_identity

ROBOT = "RP1-01"
SN = "016F-Test-1a"
CONTEXT = {"robot_id": ROBOT, "relay_url": "http://127.0.0.1:9305",
           "station_url": "http://127.0.0.1:18980", "station_token_file": "/unused/viewer-token.txt"}
HEADER = {"schema": 2, "robot_id": ROBOT, "sn": SN, "archive_id": "test", "hw_fingerprint": "hw"}
ACTIVE = {"segment_id": "current", "robot_id": ROBOT, "source_kind": "ros2", "state": "recording", "sn": SN}
HISTORY = {**ACTIVE, "segment_id": "previous", "sn": "old", "state": "sealed"}


def station(monkeypatch, *, header=None, installed=SN, legacy=None, **overrides):
    def read(context, request):
        assert context == CONTEXT and request == {"op": "read"}
        return {"robot_id": ROBOT, "header": header, "installed_sn": installed, "hw_fingerprint": "hw",
                "sn": header["sn"] if header else installed, "events": [], **overrides}

    def latest(context):
        assert context == CONTEXT and installed is None
        return {"robot_id": ROBOT, "sn": legacy, "entries": [{"sn": "old"}]}

    monkeypatch.setattr(ledger_sync, "station_ledger", read)
    monkeypatch.setattr(robot_result_sync, "station_exchange", latest)


@pytest.mark.parametrize("header, installed, legacy, source", [
    (None, SN, None, "collector"),
    (HEADER, SN, None, "collector"),
    (HEADER, None, None, "ledger"),
    (None, None, SN, "collector"),
])
def test_only_live_registration_establishes_identity(monkeypatch, header, installed, legacy, source):
    station(monkeypatch, header=header, installed=installed, legacy=legacy)
    listing = {"segments": [HISTORY, ACTIVE], "active_segment_id": ACTIVE["segment_id"]}
    result = resolve_robot_identity({**CONTEXT, "sn": "ignore-ui-selection"}, listing)
    assert result == {"sn": SN, "robot_id": ROBOT, "source": source, "reason": "", "conflict": False}


def test_no_previous_context_run_or_local_sn_fallback(monkeypatch):
    station(monkeypatch)
    assert resolve_robot_identity(CONTEXT)["sn"] == SN
    station(monkeypatch, installed=None, legacy_entries=[{"sn": "old"}])
    listing = {"segments": [HISTORY, ACTIVE], "active_segment_id": ACTIVE["segment_id"]}
    result = resolve_robot_identity({**CONTEXT, "sn": "old"}, listing)
    assert not result["sn"] and not result["conflict"] and "未登记" in result["reason"]
    assert not resolve_robot_identity(None, listing)["sn"]


@pytest.mark.parametrize("overrides", [
    {"robot_id": "other"}, {"source_kind": "simulated"}, {"installed": "a-different-serial"},
    {"installed": None, "legacy": SN.lower()}, {"header": {**HEADER, "robot_id": "other"}},
    {"header": {**HEADER, "schema": 1}}, {"hw_fingerprint": "other-hardware"},
    {"installed": None, "hw_fingerprint": None, "os_changed": True}, {"sn": "unexpected"},
    {"header": None, "installed": " "}, {"header": None, "installed": "x\nY"},
    {"header": None, "installed": "x" * 97},
])
def test_ambiguity_never_overwrites_or_chooses_registration(monkeypatch, overrides):
    station(monkeypatch, **{"header": HEADER, **overrides})
    result = resolve_robot_identity(CONTEXT)
    assert not result["sn"] and result["conflict"] and "诊断编号" in result["reason"]


@pytest.mark.parametrize("rows", [
    [], [ACTIVE, ACTIVE], [{**ACTIVE, "sn": "old"}], [{**ACTIVE, "robot_id": "other"}],
    [{**ACTIVE, "source_kind": "simulated"}], [{**ACTIVE, "state": "sealed"}],
])
def test_active_segment_must_match_registration(monkeypatch, rows):
    station(monkeypatch)
    result = resolve_robot_identity(CONTEXT, {"segments": rows, "active_segment_id": "current"})
    assert not result["sn"] and result["conflict"]


@pytest.mark.parametrize("field,value", [
    ("source_kind", "simulated"), ("relay_url", "http://example.invalid"),
    ("station_url", "http://example.invalid"), ("robot_id", ""),
])
def test_reject_invalid_context_before_any_transport(monkeypatch, field, value):
    monkeypatch.setattr(ledger_sync, "station_ledger", lambda *_: pytest.fail("unexpected transport"))
    assert not resolve_robot_identity({**CONTEXT, field: value})["sn"]


def test_archive_error_cannot_fall_back_to_latest_and_leak_remote_response(monkeypatch, caplog):
    def interrupted(*args):
        raise httpx.ReadTimeout("Authorization: Bearer transient_credential")

    monkeypatch.setattr(ledger_sync, "station_ledger", interrupted)
    monkeypatch.setattr(robot_result_sync, "station_exchange", lambda *_: pytest.fail("unexpected fallback"))
    result = resolve_robot_identity(CONTEXT)
    assert not result["sn"] and not result["conflict"] and "诊断编号" in result["reason"]
    logged = logging_setup.JsonRedactingFormatter("desktop").item(caplog.records[-1])
    assert logged["exc_type"] == "ReadTimeout" and logged["incident"] in result["reason"]
    assert "transient_credential" not in str(result) + str(logged)


def test_worker_queries_only_authenticated_read_routes_with_real_archive(tmp_path, monkeypatch):
    home = tmp_path / "robot"
    home.mkdir()
    root = home / "managed"
    monkeypatch.setattr(collector_runtime, "_fingerprints", lambda: ("os", "hardware"))
    collector_runtime._factory_ledger(home, root, {"op": "bind", "robot_id": ROBOT, "sn": SN, "bound_by": "fixture"})
    original = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    viewer = tmp_path / "viewer-token.txt"
    viewer.write_text("viewer-fixture")
    (tmp_path / "station-token.txt").write_text("native-fixture")
    requests = []

    def station_request(request):
        assert request.headers["authorization"] == "Bearer viewer-fixture"
        assert request.headers["x-rp1-station-token"] == "native-fixture"
        assert request.url.host == "127.0.0.1" and request.method == "POST"
        payload = json.loads(request.content)
        assert payload.pop("relay_url") == CONTEXT["relay_url"]
        requests.append(request.url.path)
        if request.url.path == "/api/v1/station/factory-ledger":
            assert payload == {"robot_id": ROBOT, "op": "read"}
            result = collector_runtime._factory_ledger(home, root, payload)
        else:
            assert payload == {"robot_id": ROBOT, "entries": []}
            result = collector_runtime._factory_latest(home, root, payload)
        return httpx.Response(200, json=result)

    client = httpx.Client
    transport = httpx.MockTransport(station_request)
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=transport, **kw))
    result = resolve_robot_identity({**CONTEXT, "station_token_file": str(viewer)})
    assert result["sn"] == SN and result["source"] == "ledger"
    assert requests == ["/api/v1/station/factory-ledger", "/api/v1/station/factory-latest"]
    assert original == {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
