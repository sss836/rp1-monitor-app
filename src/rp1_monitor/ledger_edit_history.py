"""Recognise audited edits already represented by an immutable robot receipt.

Only needed when several archived forms have no direct source-token match. Never
copy an edit onto a new measurement or choose one by the order of the backups.
"""

import hashlib
import json
import logging

from . import factory_ledger as core
from . import robot_result_sync as robot
from .factory_result_summary import EDITABLE_FIELDS
from .factory_traceability import encoded
from .logging_setup import new_incident
from .motion_merge import snapshot


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _robot_token(entry, identity):
    row = entry["row"]
    if (row["sample_id"], row["row_key"], row["robot_id"], row["model_dof"]) != identity or (
        row["source_kind"] != "ros2"
        or entry["row_key"] != row["row_key"]
        or not core.utc_time(entry["observed_at"])
        or entry["record_id"] != robot._record_id(entry["observed_at"], row)
    ):
        raise ValueError("机器人记录与本轮身份不一致")
    return _sha("robot:" + entry["record_id"])


def _board_input(db, identity, row):
    sn, key, robot_id, _ = identity
    batch = row["board_batch"]
    (raw,) = db.execute(
        "SELECT payload FROM board_assessments WHERE sn=? AND sha256=?", (sn, batch)
    ).fetchone()
    assessment = json.loads(raw)
    assessed = core.utc_time(assessment.pop("assessed_at"))
    if (
        not assessed
        or assessed != core.utc_time(row["board_assessed_at"])
        or _sha(encoded(assessment)) != batch
        or assessment.get("review_of")
    ):
        raise ValueError("自检批次与原件不一致")
    code = key.removeprefix("SYS-001/")
    sha = assessment["inputs"][code]
    (payload,) = db.execute(
        "SELECT payload FROM board_evidence WHERE sn=? AND plugin_id=? AND sha256=?",
        (sn, code, sha),
    ).fetchone()
    original = json.loads(payload)
    if (
        _sha(payload) != sha
        or original["robot_id"] != robot_id
        or original["source_kind"] != "ros2"
        or original.get("sn", sn) != sn
        or original.get("simulated")
        or original.get("id", code) != code
        or not core.utc_time(original["created_at"])
    ):
        raise ValueError("自检输入与原件不一致")
    return original


def _motion_token(identity, segments, remote, manifests):
    sn, key, robot_id, _ = identity
    refs = []
    for item in segments:
        uid = item["segment_id"]
        if (
            item["sn"] != sn
            or item["robot_id"] != robot_id
            or item["source_kind"] != "ros2"
            or item["test_type"] != robot.MOTION_ROWS[key]
            or item["summary"]["error"]
            or item["state"] not in ("sealed", "interrupted")
            or not core.utc_time(item["started_at"]) < core.utc_time(item["ended_at"])
            or {k: v for k, v in item.items() if k != "summary"} != manifests[uid]
        ):
            raise ValueError("动作片段与原件不一致")
        refs.append([uid, item["sha256"]])
    if not refs or len({r[0] for r in refs}) != len(refs):
        raise ValueError("动作片段引用不唯一")
    if remote and "record_id" in remote:
        return _sha(encoded([_robot_token(remote, identity), refs]))
    return None


def _source_token(db, identity, source, manifests):
    sn, key, _, dof = identity
    inputs = source["evidence_inputs"]
    if (
        source["sample_id"] != sn
        or source["row_key"] != key
        or source["source_kind"] != "ros2"
        or source["model"] != f"{dof}轴"
    ):
        raise ValueError("来源与样品不一致")
    if key in robot.MOTION_ROWS:
        segments, remote = inputs
        token = _motion_token(identity, segments, remote, manifests)
        if token:
            return token
    elif len(inputs) == 1:
        return _robot_token(inputs[0], identity)
    elif len(inputs) != 3 or _board_input(db, identity, source) != inputs[0]:
        raise ValueError("旧批次原件不一致")
    parts = [sn, key, dof, "ros2", inputs, source["criterion"], source["criterion_source"]]
    if source.get("board_batch"):
        parts.append(source["board_batch"])
    return _sha(encoded(parts))


def _audit_pair(groups, edit):
    # Use the originating backup. Two workstations can legitimately give the same
    # input different local paths. Never splice fields from different backups.
    matches = set()
    for tables in groups:
        if edit not in tables["report_edits"]:
            continue

        def same(row):
            return all(row[k] == edit[k] for k in ("sn", "row_key", "source_token"))

        (history,) = [r for r in tables["report_edit_history"] if same(r)]
        (original,) = [r for r in tables["report_source_history"] if same(r)]
        if history["origin"] != "local_edit" or history["after_json"] != edit["fields"]:
            raise ValueError("人工修改轨迹不完整")
        matches.add((history["changed_at"], history["before_json"], original["snapshot"]))
    ((timestamp, before, raw),) = matches
    fields, source, prior = json.loads(edit["fields"]), json.loads(raw), json.loads(before)
    if (
        set(fields) != EDITABLE_FIELDS
        or set(prior) != EDITABLE_FIELDS
        or any(source[k] != prior[k] for k in prior)
        or any(prior[k] != fields[k] for k in prior if k not in ("notes", "verdict"))
    ):
        raise ValueError("原始实测字段被修改")
    return timestamp, source, fields


def _receipt(db, identity, event):
    entry = event["summary"]["entry"]
    if (
        event["kind"] != "measurement"
        or event["legacy_record_id"] != entry["record_id"]
        or not core.actual_time(event)
        or core._invalid_identity(event, identity[2])
        or not db.execute(
            "SELECT 1 FROM ledger_events WHERE event_id=? AND on_backend=1", (event["event_id"],)
        ).fetchone()
    ):
        raise ValueError("缺少平台确认的实测回执")
    _robot_token(entry, identity)
    return entry


def _head_boundary(store, identity, states, entry, measured, manifests):
    sn, key, _, _ = identity
    row = entry["row"]
    if key in core.BOARD_ROWS:
        parent = states["SYS-001"]
        raw = _board_input(store.db, identity, row)
        stamp = core.utc_time(raw["created_at"])
        if (
            parent["status"] != "有效"
            or parent["board_batch"] != row["board_batch"]
            or stamp != core.utc_time(entry["observed_at"])
        ):
            return None
        # A station which performed the current check still has the local
        # measurement token. Another station may only have its robot receipt.
        if measured != _robot_token(entry, identity):
            source = snapshot(store, sn, key, measured)
            if (
                source.get("board_batch") != row["board_batch"]
                or _source_token(store.db, identity, source, manifests) != measured
                or robot._entry(sn, identity[2], identity[3], source, stamp) != entry
            ):
                return None
        return stamp
    source = snapshot(store, sn, key, measured)
    segments, remote = source["evidence_inputs"]
    if remote != entry or _source_token(store.db, identity, source, manifests) != measured:
        return None
    start, end = core.utc_time(row["started_at"]), core.utc_time(row["ended_at"])
    (latest,) = [
        m
        for m in manifests.values()
        if m["test_type"] == robot.MOTION_ROWS[key] and core.utc_time(m["ended_at"]) >= end
    ]
    if (
        start < end
        and latest["state"] == "sealed"
        and latest["segment_id"] in {m["segment_id"] for m in segments}
        and start == core.utc_time(latest["started_at"])
        and end == core.utc_time(latest["ended_at"])
        and core.entry_time(entry) == end
    ):
        return start
    return None


def accounted_edits(store, sn, key, versions, states, events, measured, groups):
    """True only when every old form is accounted for and the active mirror is exact."""
    if key not in robot.MOTION_ROWS and key not in core.BOARD_ROWS:
        return False
    try:
        state = states[key]
        if (
            state["status"] != "有效"
            or state["frontier"] != [state["head"]]
            or len({e["source_token"] for e in versions}) != len(versions)
        ):
            return False
        db = store.db
        local = db.execute(
            "SELECT sn,row_key,source_token,fields FROM report_edits WHERE sn=? AND row_key=?",
            (sn, key),
        ).fetchone()
        if local and dict(local) not in versions:
            return False
        head = events[state["head"]]
        row = core._row(head)
        identity = sn, key, row["robot_id"], row["model_dof"]
        if (
            not row["robot_id"]
            or row["model_dof"] not in (24, 28)
            or store.model_dof(sn) != row["model_dof"]
        ):
            return False
        current = _receipt(db, identity, head)
        (cached,) = db.execute(
            "SELECT payload FROM robot_result_cache WHERE sn=? AND row_key=?", (sn, key)
        ).fetchone()
        if json.loads(cached) != current:
            return False
        manifests = (
            {
                uid: json.loads(payload)
                for uid, payload in db.execute(
                    "SELECT segment_id,manifest FROM segments WHERE sn=?", (sn,)
                )
            }
            if key in robot.MOTION_ROWS
            else {}
        )
        cutoff = _head_boundary(store, identity, states, current, measured, manifests)
        if not cutoff:
            return False
        by_time = {}
        for event in events.values():
            if event["row_key"] == key and event["kind"] == "measurement":
                observed = core.utc_time(event["summary"]["entry"]["observed_at"])
                if not observed:
                    return False
                by_time.setdefault(observed, []).append(event)
        current_forms = 0
        for edit in versions:
            stamp, source, fields = _audit_pair(groups, edit)
            token = edit["source_token"]
            if (
                edit["sn"] != sn
                or source["source_token"] != token
                or token != _source_token(db, identity, source, manifests)
            ):
                return False
            changed = core.utc_time(stamp)
            (event,) = by_time[changed]
            receipt = _receipt(db, identity, event)
            edited = {**source, **fields}
            tested = max(robot._input_times(source["evidence_inputs"], {}))
            if "tested_at" in receipt["row"]:
                edited["tested_at"] = tested.isoformat()
            # Recreate the original wire format, including legacy truncation, and
            # compare the entire record. A shared text prefix never decides a row.
            if (
                tested > changed
                or robot._entry(sn, row["robot_id"], row["model_dof"], edited, changed) != receipt
            ):
                return False
            if event == head:
                current_forms += 1
            elif (
                max(changed, core.actual_time(event)) >= cutoff
                or key in core.BOARD_ROWS
                and source.get("board_batch") == row["board_batch"]
            ):
                return False
        return current_forms == int(key in robot.MOTION_ROWS)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError) as error:
        # Keep manual review on incomplete or ambiguous history. Avoid logging
        # the offending evidence, which may include workstation-local paths.
        logging.getLogger("rp1.factory").warning(
            "ledger.edit_history.unverified",
            extra={"incident": new_incident(), "row_key": key, "error_type": type(error).__name__},
        )
        return False
