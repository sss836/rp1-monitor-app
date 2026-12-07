"""T7: whole-machine presence payloads match the shared JSON Schema.

docs/contracts/whole-machine-presence.schema.json is a byte-identical copy of the schema
owned by rp1-system-test-factory (same path). Update both repositories together.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

jsonschema = pytest.importorskip("jsonschema")

from rp1_monitor import display_presence  # noqa: E402
from rp1_monitor.display_presence import MFG_INTERVAL_MS, DisplaySession, observation  # noqa: E402

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "docs/contracts/whole-machine-presence.schema.json")
                    .read_text(encoding="utf-8"))
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)


class Recorder:
    def __init__(self, *args, **kwargs):
        self.cookies = SimpleNamespace(set_cookie=lambda cookie: None)
        self.sent = []

    def request(self, method, path, *, body, headers, cancel_event):
        self.sent.append(json.loads(body))

    def cancel_current_request(self):
        pass


def session(tmp_path, monkeypatch, system, workstation):
    monkeypatch.setattr(display_presence, "JsonHttpClient", Recorder)
    source = SimpleNamespace(
        system=system, workstation_type=system, workstation=workstation, user={"id": str(uuid4())},
        generation=1, expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        base_url="https://platform.invalid", cookies=[], csrf=lambda: "csrf")
    return DisplaySession(source, tmp_path, ca_file=None, allow_http=False)


def test_schema_is_valid():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


@pytest.mark.parametrize("system,workstation", [("MFG", "PC-01"), ("MFG", None), ("RD", None)])
def test_generated_payloads_pass_the_schema(tmp_path, monkeypatch, system, workstation):
    s = session(tmp_path, monkeypatch, system, workstation)
    rows = [observation({"robot_id": "robot-1", "source_kind": "ros2"}, online=True)]
    for robots in ([], [{"robot_id": "robot-1", "online": True}], rows if rows[0] else []):
        assert s.send(robots)
    for body in s.transport.sent:
        errors = sorted(VALIDATOR.iter_errors(body), key=str)
        assert not errors, errors
    first = s.transport.sent[0]
    if system == "MFG":
        assert first["sharing_interval_seconds"] == MFG_INTERVAL_MS // 1000
        assert 30 <= first["sharing_interval_seconds"] <= 600
        assert first.get("source_id") == workstation
    else:
        assert "sharing_interval_seconds" not in first


def test_reporting_period_stays_inside_the_contract():
    period = SCHEMA["properties"]["sharing_interval_seconds"]
    assert period["minimum"] <= MFG_INTERVAL_MS // 1000 <= period["maximum"]
