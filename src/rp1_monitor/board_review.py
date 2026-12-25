"""Verify a schema-1 review of one assessment, independent of receipt or edit order."""

import hashlib
import json
from uuid import UUID


def _digest(value):
    body = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(body.encode()).hexdigest()


def candidate(events, states):
    """No heuristic based on notes, upload station, edit time, HLC or verdict priority."""
    parent = states.get("SYS-001", {})
    if parent.get("status") != "冲突" or not parent.get("board_batch"):
        return None
    group = [e for e in events if e["event_id"] in parent["frontier"]]
    decisions = [e for e in group if e["verdict"] != "待复核"]
    if len(decisions) != 1 or decisions[0]["verdict"] not in ("通过", "不通过"):
        return None
    if not all(e["kind"] == "measurement" and e["legacy_record_id"] for e in group):
        return None
    return decisions[0]


def verified(core, event, states, tables, robot):
    """The frozen source, raw inputs, explicit edit and robot mirror must all agree."""
    try:
        return _verify(core, event, states, tables, robot)
    except (KeyError, TypeError, ValueError, AttributeError, StopIteration, RecursionError):
        return False


def _verify(core, event, states, tables, robot):
    sn = event["sn"]
    entry = event["summary"]["entry"]
    row = entry["row"]
    batch = row["board_batch"]
    if (
        not robot
        or row["robot_id"] != robot
        or not core.actual_time(event)
        or entry["record_id"] != event["legacy_record_id"]
        or entry["record_id"] != _digest([entry["observed_at"], row])
        or core.board_issue(states)
    ):
        return False
    assessment = next(
        a for a in tables["board_assessments"] if a["sha256"] == batch and a["sn"] == sn
    )
    obj = json.loads(assessment["payload"])
    UUID(obj["batch_id"])
    if (
        obj.pop("assessed_at") != row["board_assessed_at"]
        or _digest(obj) != batch
        or set(obj["inputs"]) != set(core.BOARD_CASE_CODES)
    ):
        return False
    raw = {(e["plugin_id"], e["sha256"]): e for e in tables["board_evidence"] if e["sn"] == sn}
    for code, sha in obj["inputs"].items():
        fact = raw[code, sha]
        body = json.loads(fact["payload"])
        if (
            hashlib.sha256(fact["payload"].encode()).hexdigest() != sha
            or body["robot_id"] != robot
            or body["source_kind"] != row["source_kind"]
            or body["report_id"] != fact["report_id"]
            or body.get("id", code) != code
            or obj["checks"][code]["label"] != "通过"
        ):
            return False

    def matching(name):
        return (r for r in tables[name] if r["sn"] == sn and r["row_key"] == "SYS-001")

    if not any(json.loads(r["payload"]) == entry for r in matching("robot_result_cache")):
        return False
    for rec in matching("report_source_history"):
        source = json.loads(rec["snapshot"])
        if (
            source.get("board_batch") != batch
            or source.get("verdict") != "待复核"
            or source.get("board_assessed_at") != row["board_assessed_at"]
        ):
            continue
        token = _digest(
            [
                sn,
                "SYS-001",
                row["model_dof"],
                row["source_kind"],
                source["evidence_inputs"],
                source["criterion"],
                source["criterion_source"],
                batch,
            ]
        )
        if token != rec["source_token"] or source["source_token"] != token:
            continue
        decisions = set()
        for edit in matching("report_edit_history"):
            if edit["source_token"] != token:
                continue
            before, after = map(json.loads, (edit["before_json"], edit["after_json"]))
            if before.get("verdict") != after.get("verdict") and edit.get("actor"):
                decisions.add(after["verdict"])
        if decisions != {row["verdict"]}:
            return False
        for edit in matching("report_edits"):
            fields = json.loads(edit["fields"])
            if edit["source_token"] == token and all(
                fields[k] == row[k] for k in ("verdict", "actual_result")
            ):
                return True
    return False
