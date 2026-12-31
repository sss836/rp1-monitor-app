"""Mirror bounded result summaries through the native station's verified robot connection."""

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

import httpx

from . import factory_traceability as trace
from .collector_runtime import MOTOR_RESULT_KEYS, board_rank, legacy_summary_fields, prefer_latest
from .deploy_policy import station_headers
from .factory_client import FactoryClient, FactoryClientError, _local_url
from .factory_ledger import BOARD_GROUP, entry_time, result_time
from .factory_result_summary import VERDICTS, report_rows
from .factory_store import is_free_session

_FIELDS = ("case_code", "source_id", "test_name", "level", "category", "source_kind", "verdict",
           "actual_result", "started_at", "ended_at", "operator", "notes", "soc_summary",
           "criterion", "criterion_source", "station_id", "board_batch", "board_assessed_at", "tested_at")
_SOURCES = {"human", "ros2", "socketcan", "hardware", "version_bound_encoder_observation",
            "version_bound_zero_reference_observation"}
MOTION_ROWS = {
    "SYS-009": "standing",
    "SYS-010/walking": "walking",
    "SYS-010/running": "running",
    "SYS-011": "stunt",
}
_MOTION_SPAN = re.compile(r"^第\d+段：[^；\n]+；采集起始 (\S+)；结束 (\S+)；单调采集时长 ", re.MULTILINE)


def _utc(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo and stamp.utcoffset() is not None:
                return stamp.astimezone(timezone.utc)
        except (OverflowError, ValueError):
            pass
    return None


def _input_times(items, attachments):
    # Inspect the saved result boundary, never the later report-opening/import time.
    for index, item in enumerate(items):
        if isinstance(item, list):
            yield from _input_times(item, attachments)
        elif isinstance(item, dict):
            head = item.get("result") if isinstance(item.get("result"), dict) else item
            if stamp := result_time(head):
                yield stamp
        elif isinstance(item, str) and item in attachments:
            body = items[index + 1] if index + 1 < len(items) else None
            receipt = body.get("result") if isinstance(body, dict) else None
            if not result_time(receipt):
                yield attachments[item]


def _record_id(timestamp, data):
    identity = json.dumps([timestamp, data], sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(identity).hexdigest()


def legacy_motor_id(entry):
    """Identify the old cut version of this exact measurement, even on a hash-only ledger."""
    if entry["row_key"] in MOTOR_RESULT_KEYS:
        previous = legacy_summary_fields(entry["row"])
        if previous != entry["row"]:
            return _record_id(entry["observed_at"], previous)
    return None


def _entry(sn, robot_id, dof, row, stamp):
    if not stamp or row["source_kind"] not in _SOURCES or row["verdict"] == "未测试":
        return None
    data = {key: row[key] for key in _FIELDS if key in row}
    if row["row_key"] not in MOTOR_RESULT_KEYS:
        data = legacy_summary_fields(data)
    data.update(sample_id=sn, robot_id=robot_id, model_dof=dof, row_key=row["row_key"])
    timestamp = stamp.isoformat()
    return dict(row_key=row["row_key"], observed_at=timestamp,
                record_id=_record_id(timestamp, data), row=data)


def source_clocks(store, sn):
    attachments = {}
    for row in store.db.execute("SELECT payload FROM attachments WHERE sn=? AND item=1", (sn,)):
        attachment = json.loads(row[0])
        stamp = _utc(attachment.get("created_at"))
        if stamp:
            attachments[attachment["sha256"]] = stamp
    edits = {}
    for row in store.db.execute(
            "SELECT row_key,changed_at,source_token,json_extract(before_json,'$.verdict') IS NOT "
            "json_extract(after_json,'$.verdict') AS decided FROM report_edit_history "
            "WHERE sn=? AND origin='local_edit' ORDER BY sequence", (sn,)):
        key = (row["row_key"], row["source_token"])
        prior = edits.get(key)
        stamp = _utc(row["changed_at"])
        if not stamp or (prior and _utc(prior["changed_at"]) > stamp):
            continue
        decided = row["changed_at"] if row["decided"] or not prior else prior["decided_at"]
        edits[key] = dict(row, decided_at=decided)
    return attachments, edits


def _motion_matches(row, inputs, remote):
    kind = MOTION_ROWS.get(row["row_key"])
    if not kind or not inputs or not isinstance(inputs[0], list):
        return []
    recorded = remote["row"]
    latest_span = (_utc(recorded.get("started_at")), _utc(recorded.get("ended_at")))
    if recorded.get("source_kind") != "ros2" or None in latest_span:
        return []
    # The old protocol has no segment IDs. Link only a unique match of both original times
    # for this robot, sample and test. Ignore spans split by the old text length limit.
    spans = {(_utc(start), _utc(end)) for start, end in _MOTION_SPAN.findall(recorded.get("actual_result", ""))}
    spans.add(latest_span)
    found = {}
    for segment in inputs[0]:
        if (segment["test_type"] != kind or segment["sn"] != recorded["sample_id"]
                or segment["robot_id"] != recorded["robot_id"] or segment["source_kind"] != "ros2"
                or segment["state"] == "recording" or segment.get("summary", {}).get("error")):
            continue
        span = (_utc(segment["started_at"]), _utc(segment["ended_at"]))
        if None not in span and span in spans:
            found.setdefault(span, []).append(segment)
    if len(found.get(latest_span, ())) != 1:
        return []
    return [matches[0] for _, matches in sorted(found.items()) if len(matches) == 1]


def _remote_source(store, sn, row, remote, motion):
    row.update({key: value for key, value in remote["row"].items() if key in _FIELDS and key != "station_id"})
    reference = f"机器人 {remote['row']['robot_id']} 保存的结果摘要 · {remote['observed_at']} · {remote['record_id']}"
    if station_id := remote["row"].get("station_id"):
        reference += f" · 原记录工位 {station_id}"
    row.update(evidence=reference, robot_summary=reference, original_verdict=row["verdict"],
               edited=False, source_token=hashlib.sha256(("robot:" + remote["record_id"]).encode()).hexdigest(),
               record_id=str(uuid5(NAMESPACE_URL, f"rp1-robot-result:{sn}:{row['row_key']}:{remote['record_id']}")))
    # Record the imported summary and its original identity in the exportable audit.
    trace.remember_source(store.db, sn, dict(row, evidence_inputs=[remote]))
    prior_token = row["source_token"]
    if motion:
        references = [[segment["segment_id"], segment["sha256"]] for segment in motion]
        token = hashlib.sha256(trace.encoded([prior_token, references]).encode()).hexdigest()
        row.update(source_token=token, record_id=str(uuid5(NAMESPACE_URL, f"rp1-motion:{token}")),
                   evidence=reference + "\n" + "\n".join(
                       str(store.packages / segment["segment_id"] / "manifest.json") for segment in motion))
        trace.remember_source(store.db, sn, dict(row, evidence_inputs=[motion, remote]))
    return prior_token


def select_board(board, cached, keys):
    """Filter the working copy only. Never fill gaps from another snapshot."""
    remote = board_rank(cached.get("SYS-001", {}).get("row", {}))
    local = board_rank({"board_batch": board.get("board_batch"),
                        "board_assessed_at": (board.get("assessment") or {}).get("assessed_at")}) if board else None
    legacy = entry_time(cached.get("SYS-001", {})) if not remote else None
    newer_legacy = bool(local and legacy and legacy > local[0])
    if board and board["executed"] and not newer_legacy and (not remote or (local and local > remote)):
        for key in keys:
            cached.pop(key, None)
        return board
    for key in keys:
        if key in cached and board_rank(cached[key]["row"]) != remote:
            cached.pop(key)
    return None if newer_legacy or (remote and remote != local) else board


def _matches_original(local, remote):
    """Match the complete schema-1 projection, including the two independently derived IDs."""
    if not local or not remote:
        return False
    original = remote["row"]
    return (
        local["row_key"] == remote["row_key"] == original.get("row_key")
        and local["observed_at"] == remote["observed_at"]
        and isinstance(original.get("station_id"), str)
        and dict(local["row"], station_id=original["station_id"]) == original
        and local["record_id"] == _record_id(local["observed_at"], local["row"])
        and remote["record_id"] == _record_id(remote["observed_at"], original)
    )


def _same_station_copy(local, remote):
    """Existing motor/hand-side copies already have an independent source identifier."""
    if not local or not remote:
        return False
    key, kind = local["row_key"], remote["row"].get("source_kind")
    return (
        (key in MOTOR_RESULT_KEYS and kind == "ros2")
        or (key in ("SYS-013/left", "SYS-013/right") and kind == "socketcan")
    ) and _matches_original(local, remote)


def _hand_child(sn, robot_id, dof, row, hand):
    side = hand["side"]
    child = dict(row, row_key="SYS-013/" + side, level="子项", source_id=side,
                 test_name=("左手" if side == "left" else "右手") + "动作测试",
                 started_at=hand["started_at"], ended_at=hand["ended_at"], notes="", operator="",
                 actual_result=hand["reason"], verdict=hand["verdict"])
    return _entry(sn, robot_id, dof, child, _utc(hand["ended_at"]))


def _cached_entry(store, sn, key):
    with store.lock:
        cached = store.db.execute(
            "SELECT payload FROM robot_result_cache WHERE sn=? AND row_key=?", (sn, key)
        ).fetchone()
    return json.loads(cached[0]) if cached else None


def _operator_original(sn, key, inputs, entry):
    """Only intact operator receipts. Linked SOC/segment evidence has independent merge rules."""
    if not inputs or entry["row"].get("sample_id") != sn:
        return False
    stamp = entry_time(entry)
    if not stamp or stamp != max(_input_times(inputs, {}), default=None):
        return False
    if any(v.get("sn") != sn for v in inputs if isinstance(v, dict)):
        return False
    first = inputs[0]
    if key == "SYS-002":
        return (len(inputs) == 1 and isinstance(first, dict) and first.get("source") == "operator"
                and type(first.get("lit")) is bool and _utc(first.get("observed_at")) == stamp)
    if key == "SYS-006":
        return any(isinstance(v, dict) and v.get("item") == 3 and v.get("result_id")
                   and v.get("conclusion_source") == "human" for v in inputs)
    if key == "SYS-005" and len(inputs) == 2:
        confirmation, result = inputs
        if confirmation is not None and not (
            isinstance(confirmation, dict) and confirmation.get("source") == "operator"
            and type(confirmation.get("completed")) is bool and _utc(confirmation.get("observed_at"))
        ):
            return False
        if result is None:
            return confirmation is not None
        return bool(isinstance(result, dict) and result.get("item") == 2 and result.get("result_id")
                    and result.get("conclusion_source") == "human" and _utc(result.get("created_at"))
                    and not result.get("attachment_ids") and not result.get("segment_ids"))
    kinds = {"SYS-007": "remote_estop", "SYS-008": "battery_hot_swap", "SYS-012": "remote_estop_pairing"}
    if key not in kinds or not isinstance(first, dict) or inputs[1:] != ([] if key == "SYS-012" else [[]]):
        return False
    return bool(first.get("kind") == kinds[key] and first.get("check_id")
                and first.get("conclusion_source") == "human" and _utc(first.get("observed_at")) == stamp
                and not first.get("soc_observation_ids") and not first.get("segment_ids"))


def _restored_form(store, sn, row, inputs, local, remote):
    """An original replacing its mirror must be proven before any ID-based tie-break."""
    if not inputs or not _matches_original(local, remote):
        return False
    key, kind = row["row_key"], row["source_kind"]
    if any(isinstance(v, str) and "…（摘要已截短）" in v for v in remote["row"].values()):
        return False
    if key in BOARD_GROUP and kind == "ros2":
        # The assessment digest is part of the original, including on reviewed rows.
        return bool(board_rank(local["row"]))
    if row["edited"]:
        return False
    if kind == "human":
        return _operator_original(sn, key, inputs, local)
    if key == "SYS-013" and kind == "socketcan":
        from .desktop_hand_state import verified_pair

        robot_id = local["row"]["robot_id"]
        if local["row"]["model_dof"] != 28 or not verified_pair(store, sn, robot_id, inputs):
            return False
        for hand in inputs:
            child = _hand_child(sn, robot_id, 28, row, hand)
            if not child or not _same_station_copy(child, _cached_entry(store, sn, child["row_key"])):
                return False
        return True
    return False


def _swap_copy(sn, row, inputs, local, remote):
    """Return the verified form of this exact linked check before ranking by station-dependent ID."""
    from .factory_result_summary import functional_result
    from .factory_store import hot_swap_soc_summary
    from .ledger_evidence import _older_soc_only

    if (not local or not remote or row["edited"] or row["source_kind"] != "human"
            or local["observed_at"] != remote["observed_at"] or len(inputs) != 2
            or not isinstance(inputs[0], dict) or not isinstance(inputs[1], list)):
        return None
    head, observed = inputs
    stamp = entry_time(local)
    links = head.get("soc_observation_ids")
    robot = local["row"]["robot_id"]
    if (head.get("sn") != sn or head.get("kind") != "battery_hot_swap" or not head.get("check_id")
            or head.get("conclusion_source") != "human" or not stamp or _utc(head.get("observed_at")) != stamp
            or not isinstance(links, list) or not links or not all(isinstance(k, str) and k for k in links)
            or len(set(links)) != len(links)
            or any(isinstance(v, str) and "…（摘要已截短）" in v for v in remote["row"].values())):
        return None
    ids = set(links)
    if any(not isinstance(v, dict) or not isinstance(v.get("observation_id"), str) for v in observed):
        return None
    selected = [v for v in observed if v["observation_id"] in ids]
    if (len(selected) != len(ids) or {v["observation_id"] for v in selected} != ids
            or any(v.get("sn") != sn or v.get("robot_id") != robot or v.get("source_kind") != "ros2"
                   or not v.get("session_id") or not _utc(v.get("created_at"))
                   or _utc(v["created_at"]) > stamp for v in selected)):
        return None
    if len(selected) == len(observed):
        return "original" if _matches_original(local, remote) else None
    if not _older_soc_only(sn, local["row"], [head, selected], inputs, stamp):
        return None
    # Only the number of unrelated historical SOC captures can differ. Recompute
    # the full original form, including the associated SOC sessions and both IDs.
    projected = dict(row, actual_result=functional_result(head, selected),
                     soc_summary=hot_swap_soc_summary(selected, links))
    linked = _entry(sn, robot, local["row"]["model_dof"], projected, stamp)
    return "history" if _matches_original(linked, remote) else None


def _same_manual_form(store, sn, row, inputs, edit, last_edit, local, remote):
    """No sample, one matching unmodified manual decision, even on a different PC."""
    if (inputs or not row["edited"] or not edit or not last_edit or not _matches_original(local, remote)
            or local["row"]["source_kind"] != "human" or edit["source_token"] != row["source_token"]
            or _utc(last_edit["changed_at"]) != _utc(local["observed_at"])):
        return False
    with store.lock:
        records = store.db.execute(
            "SELECT after_json FROM report_edit_history WHERE sn=? AND row_key=? AND source_token=? "
            "AND changed_at=? AND origin='local_edit'",
            (sn, row["row_key"], edit["source_token"], last_edit["changed_at"]),
        ).fetchall()
    return bool(records and all(json.loads(item[0]) == json.loads(edit["fields"]) for item in records))


def _unverified_result(row, inputs, local, remote):
    """Inspect the originals before any same-time ordering by hash can hide a conflict."""
    if (not local or not remote or row["edited"] or entry_time(local) != entry_time(remote)):
        return None
    key = row["row_key"]
    candidate = (row["source_token"], row["verdict"], False, entry_time(local))
    if key == "SYS-013" and row["source_kind"] == "socketcan" and len(inputs) == 2:
        return candidate, "左右手原件与摘要未能相互验证，请核对设备、固件和采集时间"
    if (key in {"SYS-002", "SYS-005", "SYS-006", "SYS-007", "SYS-008", "SYS-012"}
            and inputs and row["source_kind"] == remote["row"].get("source_kind") == "human"
            and local["observed_at"] == remote["observed_at"]):
        if row["verdict"] != remote["row"]["verdict"]:
            return candidate, f"人工原件为{row['verdict']}，同一时刻的摘要为{remote['row']['verdict']}"
        if (key == "SYS-008" and isinstance(inputs[0], dict) and inputs[0].get("soc_observation_ids")
                and remote["row"].get("soc_summary") and row.get("soc_summary") != remote["row"]["soc_summary"]):
            return candidate, "本次热换电关联的 SOC 读数与同一时刻的摘要不一致"
    return None


def project_row(store, sn, dof, robot_id, row, inputs, clocks, edit, remote, *, syncing):
    attachments, edit_times = clocks
    # SOC captures are supporting evidence; only a human hot-swap conclusion
    # (or a saved report decision) replaces a previously completed test.
    timed_inputs = inputs[:1] if row["row_key"] == "SYS-008" else inputs
    times = list(_input_times(timed_inputs, attachments))
    measured = max(times, default=None)
    last_edit = edit_times.get((row["row_key"], edit["source_token"])) if edit else None
    if row["edited"] and last_edit:
        measured = measured or _utc(last_edit["decided_at"])
        stamp = _utc(last_edit["changed_at"])
        if stamp:
            times.append(stamp)
    content = row
    if row["edited"] and not row["source_kind"]:
        content = dict(row, source_kind="human")
    if measured and max(times, default=measured) > measured and not row.get("board_batch"):
        content = dict(content, tested_at=measured.isoformat())
    local = _entry(sn, robot_id, dof, content, max(times, default=None))
    # Only an exact copy of the locally reconstructed parent can prove which
    # segments are behind a station-specific cache token.
    if (syncing and row["row_key"] == "SYS-010" and not row["edited"] and local and remote
            and remote["row"].get("source_kind") == "ros2"
            and dict(local["row"], station_id=remote["row"].get("station_id")) == remote["row"]
            and local["observed_at"] == remote["observed_at"]
            and remote["record_id"] == _record_id(remote["observed_at"], remote["row"])):
        row["_verified_parent_source"] = row["source_token"]
    motion = _motion_matches(row, inputs, remote) if remote else []
    same_observation = (motion and local and not row["edited"]
                        and max(times) == _utc(remote["row"].get("ended_at")))
    swap = _swap_copy(sn, row, inputs, local, remote) if syncing and row["row_key"] == "SYS-008" else None
    restored = syncing and (swap == "original" or _restored_form(store, sn, row, inputs, local, remote))
    unverified = _unverified_result(row, inputs, local, remote) if syncing and not restored else None
    if remote and not restored and (not local or swap == "history" or _newer(remote, local) or same_observation):
        prior_token = _remote_source(store, sn, row, remote, motion)
        local = None
        if edit and edit["source_token"] in {row["source_token"], prior_token} and last_edit:
            row.update(json.loads(edit["fields"]), edited=True)
            content = row if row.get("board_batch") else dict(
                row, tested_at=remote["row"].get("tested_at", remote["observed_at"]))
            local = _entry(sn, robot_id, dof, content, _utc(last_edit["changed_at"]))
    if syncing:
        if unverified:
            row["_unverified_result"] = unverified
        if restored or _same_station_copy(local, remote):
            # Keep the actual source station and its verified ID on later syncs too.
            local = remote
            row["_restored_summary_token"] = hashlib.sha256(
                ("robot:" + remote["record_id"]).encode()
            ).hexdigest()
        elif _same_manual_form(store, sn, row, inputs, edit, last_edit, local, remote):
            # Reuse the original ID only. Never mark a manual decision as an
            # automatic recovery or waive the before/after edit comparison.
            local = remote
        elif (motion and row.get("robot_summary") and not row["edited"]
              and remote["record_id"] == _record_id(remote["observed_at"], remote["row"])):
            # _remote_source linked verified segments to this same unedited summary.
            row["_restored_summary_token"] = prior_token
        if row["row_key"].startswith("SYS-010/") and not local and row.get("robot_summary"):
            row["_motion_summary"] = remote
        row["_robot_candidate"] = local
        row["_tested_at"] = entry_time(local or remote or {})
        row["_robot_inputs"] = inputs


def _remember(store, sn, remote):
    cached = dict(store.db.execute("SELECT row_key,payload FROM robot_result_cache WHERE sn=?", (sn,)))
    for key, entry in remote.items():
        if key in cached and not _newer(entry, json.loads(cached[key])):
            continue
        stamp, record_id = _rank(entry)
        store.db.execute("""INSERT INTO robot_result_cache VALUES (?,?,?,?,?)
            ON CONFLICT(sn,row_key) DO UPDATE SET observed_at=excluded.observed_at,
            record_id=excluded.record_id,payload=excluded.payload""",
            (sn, key, stamp.isoformat(), record_id, trace.encoded(entry)))


def board_model_entries(store, sn, robot_id, dof, mismatched):
    """Resolve a schema-1 timestamp tie only with the actual same-cycle correction."""
    from . import factory_ledger, ledger_sync

    if not mismatched or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_events'").fetchone():
        return {}
    cycle = ledger_sync.current_cycle(store, sn)[0]
    records = store.db.execute(
        "SELECT event_id,payload,on_robot FROM ledger_events WHERE sample=? AND cycle_id=? AND row_key LIKE 'SYS-001/%'",
        (sn, cycle)).fetchall()
    confirmed = {r["event_id"] for r in records if r["on_robot"]}
    events = factory_ledger.merge([json.loads(r["payload"]) for r in records])
    states = factory_ledger.project(events.values(), cycle)
    recovered = {}
    for key, previous in mismatched.items():
        state = states.get(key)
        if not state or len(state["frontier"]) != 1 or state["head"] not in confirmed:
            continue
        head = events[state["head"]]
        if head["kind"] != "measurement" or len(head["parents"]) != 1 or head["sn"] != sn:
            continue
        parent = events.get(head["parents"][0])
        if (not parent or parent["row_key"] != key or parent["legacy_record_id"] != previous["record_id"]
                or (parent["summary"] or {}).get("entry") != previous):
            continue
        # A change to any measurement, time, source or verdict is not a model correction.
        # Keep the original entry and its ID, never relabel a 24-axis result as 28-axis.
        entry = (head["summary"] or {}).get("entry")
        row = previous["row"]
        if (row.get("robot_id") != robot_id or row.get("sample_id") != sn or row.get("source_kind") != "ros2"
                or row.get("model_dof") not in (24, 28) or row.get("level") != "子项"
                or row.get("case_code") != "SYS-001" or row.get("row_key") != key
                or head["verdict"] != row["verdict"] or not isinstance(entry, dict)
                or head["legacy_record_id"] != entry.get("record_id")):
            continue
        if entry == _entry(sn, robot_id, dof, row, _utc(previous["observed_at"])):
            recovered[key] = entry
    return recovered


def _entries(store, sn, robot_id, *, pending_uploads=None):
    from .motion_merge import playback_only

    dof = store.model_dof(sn)
    entries = []
    for row in report_rows(store, sn, include_robot_inputs=True):
        inputs = row.get("_robot_inputs", ())
        if row.get("_robot_candidate") and not playback_only(store, row, inputs):
            entries.append(row["_robot_candidate"])
        if row["row_key"] == "SYS-013":
            for hand in inputs:
                entry = _hand_child(sn, robot_id, dof, row, hand)
                if entry:
                    original = _cached_entry(store, sn, entry["row_key"])
                    entries.append(original if _same_station_copy(entry, original) else entry)
        if row.get("zero_reference_summary"):
            zero = store.zero_reference_check(sn)
            states = {item["status"] for item in zero["report"]["results"]}
            child = dict(row, row_key="SYS-006/zero_reference", level="子项", source_id="zero_reference",
                         test_name="标零位复查", source_kind=zero["source_kind"],
                         started_at="", ended_at="", operator="", notes="",
                         verdict="不通过" if "failed" in states else "通过" if states == {"passed"} else "待复核",
                         actual_result=row["zero_reference_summary"])
            entry = _entry(sn, robot_id, dof, child, _utc(zero["saved_at"]))
            if entry:
                entries.append(entry)
    # The ledger limits the whole UTF-8 envelope. Never mark a cut motor record as synced.
    return _bounded_entries(entries, pending_uploads)


def _bounded_entries(entries, pending):
    from .factory_ledger import BOARD_GROUP, MAX_MOTOR_SUMMARY_BYTES, MAX_SUMMARY_BYTES, canonical

    waiting = set()
    for entry in entries:
        key = entry["row_key"]
        limit = MAX_MOTOR_SUMMARY_BYTES if key in MOTOR_RESULT_KEYS else MAX_SUMMARY_BYTES
        if len(canonical({"entry": entry})) <= limit:
            continue
        size = f"{limit // 1024**2} MiB" if limit >= 1024**2 else f"{limit // 1024} KiB"
        issue = f"{key} 记录超过台账单项 {size} 上限，此摘要未同步。完整记录保留在本机。"
        if pending is None:
            raise ValueError(issue)
        pending.append(issue)
        waiting.add(key)
        if key in BOARD_GROUP:
            waiting.update(BOARD_GROUP)
        if key.startswith("SYS-010/"):
            waiting.add("SYS-010")
    return [entry for entry in entries if entry["row_key"] not in waiting]


def generation(store, sn):
    with store.lock:
        row = store.db.execute("SELECT generation FROM record_dirty WHERE sn=?", (sn,)).fetchone()
        return row[0] if row else 0


def is_pending(store, sn):
    if not sn or store.free_test:
        return False
    with store.lock:
        row = store.db.execute("SELECT synced_generation FROM robot_sample_binding WHERE sample_id=?", (sn,)).fetchone()
        return generation(store, sn) > (row[0] if row and row[0] is not None else 0)


def station_exchange(context, *, sn=None, entries=()):
    body = {"robot_id": context["robot_id"], "relay_url": context["relay_url"], "entries": list(entries)}
    if sn is not None:
        body["sn"] = sn
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        response = client.post(_local_url(context["station_url"]) + "/api/v1/station/factory-latest",
                               headers={**station_headers(context), "x-rp1-observer-version": "1"}, json=body)
        if response.status_code != 200:
            try:
                detail = response.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            raise ValueError(detail if isinstance(detail, str) else f"读取或保存机器人结果返回 HTTP {response.status_code}")
        return response.json()


def recover_motion_segments(store, sn, relay_url, robot_id):
    """Read ended recording packages for the verified sample during operator review."""
    sn = store.validate_sn(sn)
    identity = {"robot_id": robot_id, "source_kind": "ros2"}
    if store.free_test or is_free_session(sn) or store.report_identity(sn) != identity:
        raise ValueError("该整机 SN 尚未绑定当前实机，不能自动取回运动原片段")

    client = FactoryClient(relay_url)
    listing = client.list_segments()
    if (client.robot_id, client.source_kind) != (robot_id, "ros2"):
        raise ValueError("运动片段来源与当前实机不符")

    local = {segment["segment_id"]: segment for segment in store.list_segments(sn)}
    dof = store.model_dof(sn)
    imported, failures = [], []
    for segment in listing["segments"]:
        identifier = segment["segment_id"]
        if (segment["sn"] != sn or identifier == listing["active_segment_id"]
                or segment["state"] == "recording" or segment["ended_at"] is None
                or (dof == 28 and segment["test_type"] == "stunt")):
            continue
        try:
            if identifier in local:
                if any(local[identifier].get(key) != value for key, value in segment.items()):
                    raise ValueError("采集端和本机的同编号片段内容不一致；本机原件已保留")
                continue
            result = client.import_segment(identifier, store, expected_info=segment)
            local[identifier] = result
            if not result["duplicate"]:
                imported.append(identifier)
        except (ValueError, OSError, sqlite3.Error) as exc:
            failures.append((identifier, exc))
            if isinstance(exc, OSError) or (isinstance(exc, FactoryClientError) and exc.status_code == 503):
                break
    if failures:
        identifier, error = failures[0]
        raise ValueError(f"取回了 {len(imported)} 段，{len(failures)} 段取回失败。片段 {identifier}：{error}") from error
    return tuple(imported)


def _rank(entry):
    stamp = _utc(entry.get("observed_at"))
    if (not stamp or not isinstance(entry.get("record_id"), str)
            or ("tested_at" in entry["row"] and not _utc(entry["row"]["tested_at"]))):
        raise ValueError("机器人记录缺少有效时间或编号")
    return stamp, entry["record_id"]


def _newer(entry, previous):
    return prefer_latest(entry, _rank(entry), previous, _rank(previous))


def _validate(result, robot_id, expected_sn=None):
    if not isinstance(result, dict) or result.get("robot_id") != robot_id or "sn" not in result:
        raise ValueError("机器人最新记录回执身份不符")
    sn, rows = result["sn"], result.get("entries")
    if expected_sn is not None and sn != expected_sn:
        raise ValueError("机器人登记的SN已改变，请重新读取")
    if not isinstance(rows, list) or (not sn and rows):
        raise ValueError("机器人摘要列表无效")
    seen = {}
    for entry in rows:
        row = entry.get("row") if isinstance(entry, dict) else None
        if (not isinstance(row, dict) or row.get("sample_id") != sn or row.get("robot_id") != robot_id
                or row.get("source_kind") not in _SOURCES or row.get("verdict") not in VERDICTS - {"未测试"}
                or any(not isinstance(row[k], str) for k in _FIELDS if k in row)
                or not isinstance(row.get("row_key"), str) or not row["row_key"]
                or row["row_key"] != entry.get("row_key") or row["row_key"] in seen):
            raise ValueError("机器人记录归属或来源不符")
        _rank(entry)
        seen[row["row_key"]] = entry
    return seen


def synchronize(store, context, *, exchange=station_exchange, ledger_exchange=None):
    """Local durable evidence is the queue. Compare actual result times after every reconnect."""
    if store.free_test:
        raise ValueError("自由测试保存在本机临时目录")
    robot_id = context["robot_id"]
    result = exchange(context)
    remote = _validate(result, robot_id)
    sn = result["sn"]
    if sn is None:
        return result, 0
    if store.validate_sn(sn) != sn or is_free_session(sn):
        raise ValueError("机器人登记的样品SN无效")
    if store.canonical_sn(sn) != sn:
        raise ValueError("此编号已更正，请核对机器人当前登记和正式铭牌再连接")
    from . import ledger_sync

    # Check the live header before importing a portable summary. Reuse this read for
    # the event exchange. Legacy stations without a ledger retain their old path.
    ledger_sync.ensure(store)
    if ledger_exchange or context.get("station_url"):
        transport = ledger_exchange or ledger_sync.station_ledger
        query = {"op": "read", "cycle_id": ledger_sync.current_cycle(store, sn)[0]}
        try:
            live = transport(context, query)
        except (ValueError, OSError, httpx.HTTPError) as exc:
            from .ledger_evidence import incident
            issue = incident("机器人台账读取失败")
            if (ledger_sync.robot_archive(store, sn) or {}).get("hw_fingerprint"):
                raise ValueError(issue) from exc
            # The compatibility path reports the original error via robot_step.
            def unavailable(*args, error=exc):
                raise error
            ledger_exchange = unavailable
        else:
            def cached_read(ctx, body):
                return live if body == query else transport(ctx, body)
            ledger_exchange = cached_read
            header = live.get("header") or {}
            if (ledger_sync.hardware_mismatch(store, sn, robot_id, live)
                    or header.get("sn", sn) != sn or live.get("installed_sn") not in (None, sn)):
                paused = ledger_sync.robot_step(store, context, sn, [], exchange=cached_read)
                return dict(result, entries=[], ledger=paused), generation(store, sn)
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        store._check_identity(sn, robot_id, "ros2")
        store.db.execute("INSERT OR IGNORE INTO robot_sample_binding(sample_id,robot_id) VALUES(?,?)", (sn, robot_id))
        _remember(store, sn, remote)
        existing = store.db.execute("SELECT dof FROM sn_models WHERE sn=?", (sn,)).fetchone()
        if existing is None and remote:
            latest = max(remote.values(), key=_rank)["row"]
            if latest.get("model_dof") in (24, 28):
                store.db.execute("INSERT INTO sn_models VALUES(?,?)", (sn, latest["model_dof"]))
        local = _entries(store, sn, robot_id)
        version = generation(store, sn)
    # Schema 2 event archive first, so its schema 1 view already holds these entries; best effort.
    ledger = ledger_sync.robot_step(store, context, sn, local,
                                    **({"exchange": ledger_exchange} if ledger_exchange else {}))
    # A schema-2 registration conflict also forbids the legacy write path. Keep local
    # changes pending until the robot and collector agree on the same sample again.
    if ledger["state"] in {"identity_conflict", "needs_identity", "cycle_behind"}:
        return dict(result, ledger=ledger), version
    changes = [e for e in local if e["row_key"] not in remote or _newer(e, remote[e["row_key"]])]
    if changes:
        result = exchange(context, sn=sn, entries=changes)
        remote = _validate(result, robot_id, sn)
        for e in changes:
            if e["row_key"] not in remote or _newer(e, remote[e["row_key"]]):
                raise ValueError("机器人尚未确认最新记录，等待重试")
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        unchanged = generation(store, sn) == version
        _remember(store, sn, remote)
        if unchanged:
            version = generation(store, sn)
        wifi_ok = "wireless_count" in ledger or not store.db.execute(
            "SELECT 1 FROM wifi_tests WHERE sn=?", (sn,)).fetchone()
        head_ok = "head_count" in ledger or not store.db.execute(
            "SELECT 1 FROM interactive_head_records WHERE sn=?", (sn,)).fetchone()
        if wifi_ok and head_ok:
            store.db.execute("UPDATE robot_sample_binding SET synced_generation=max(coalesce(synced_generation,0),?) "
                             "WHERE sample_id=? AND robot_id=?", (version, sn, robot_id))
    return dict(result, ledger=ledger), version
