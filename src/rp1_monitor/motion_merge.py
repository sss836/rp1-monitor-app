"""Prove that a change of motion evidence only added older, independent recordings."""

import hashlib
import json

from .factory_ledger import utc_time

KINDS = {
    "SYS-009": {"standing"},
    "SYS-010": {"walking", "running"},
    "SYS-010/walking": {"walking"},
    "SYS-010/running": {"running"},
    "SYS-011": {"stunt"},
}


def snapshot(store, sn, key, token):
    row = store.db.execute(
        "SELECT snapshot FROM report_source_history WHERE sn=? AND row_key=? AND source_token=?",
        (sn, key, token),
    ).fetchone()
    return json.loads(row[0]) if row else {}


def _segments(inputs):
    if isinstance(inputs, list):
        for item in inputs:
            yield from _segments(item)
    elif isinstance(inputs, dict) and "segment_id" in inputs:
        yield inputs


def playback_only(store, row, inputs):
    """A pending default generated solely by opening backed-up samples is not a retest.

    Never skip explicit edits, decisions, robot results, or new measurements.
    The original files remain available to the normal backup path.
    """
    if (row["row_key"] not in KINDS or row.get("edited") or row.get("robot_summary")
            or row["verdict"] != "待复核" or not inputs):
        return False
    groups = inputs if row["row_key"] == "SYS-010" else [inputs]
    if any(not isinstance(group,list) or len(group) != 2 or group[1] is not None for group in groups):
        return False
    observations = list(_segments(inputs))
    if not observations:
        return False
    with store.lock:
        for m in observations:
            copy = store.db.execute("SELECT value FROM ledger_meta WHERE key=?",
                                    ("motion-platform-copy:" + m["segment_id"],)).fetchone()
            if not copy or copy[0] != m.get("sha256"):
                return False
    return True


def older_only(store, sn, key, old_token, new_token, *, decision=False):
    """Do not transfer an edit to another action, robot, rule, or measurement."""
    if key not in KINDS or old_token == new_token:
        return False
    old = snapshot(store, sn, key, old_token)
    new = snapshot(store, sn, key, new_token)
    if (
        not old
        or not new
        or any(
            old.get(k) != new.get(k)
            for k in (
                "model",
                "source_kind",
                "criterion",
                "criterion_source",
                "sample_id",
                "row_key",
            )
        )
    ):
        return False
    groups = []
    for row, token in ((old, old_token), (new, new_token)):
        # Only local, measurement-derived tokens. A cached robot summary is not proof.
        inputs = row.get("evidence_inputs")
        identity = [
            sn,
            key,
            int(row["model"].removesuffix("轴")),
            row["source_kind"],
            inputs,
            row["criterion"],
            row["criterion_source"],
        ]
        if (
            hashlib.sha256(
                json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
            != token
        ):
            return False
        group = {s["segment_id"]: s for s in _segments(inputs)}
        if not group:
            return False
        groups.append(group)
    prior, current = groups
    if not prior.keys() < current.keys() or any(current[i] != s for i, s in prior.items()):
        return False
    if len({(s["robot_id"], s["source_kind"]) for s in current.values()}) != 1:
        return False
    for s in current.values():
        if (
            s["sn"] != sn
            or s["test_type"] not in KINDS[key]
            or s["state"] == "recording"
            or s["summary"]["error"]
            or not utc_time(s["started_at"])
            or not utc_time(s["ended_at"])
        ):
            return False
    for uid in current.keys() - prior.keys():
        s = current[uid]
        peers = [r for r in prior.values() if r["test_type"] == s["test_type"]]
        if key == "SYS-010" and not decision:
            # The parent spans both actions. Each child separately checks its own
            # latest measurement, including ties and manual decisions.
            peers = list(prior.values())
        if not peers and decision:
            return False
        # A newly recovered sibling can add details to the unedited SYS-010 parent.
        latest = max(peers or prior.values(), key=lambda r: utc_time(r["ended_at"]))
        if utc_time(s["ended_at"]) >= utc_time(latest["ended_at"]) or utc_time(
            s["started_at"]
        ) >= utc_time(latest["started_at"]):
            return False
    return True


def remember_observations(store, sn, cid, entries, after, history):
    """Keep the event for an already recorded motion when another PC enriches its history."""
    from . import factory_ledger as core
    from . import ledger_sync

    keys = entries.keys() & KINDS.keys() & after.keys()
    if not keys:
        return
    events = ledger_sync.local_events(store, sn, cid)
    by_id = {e["event_id"]: e for e in events}
    states = core.project(events, cid)
    for key in keys:
        event = by_id.get(states.get(key, {}).get("head"))
        token, verdict, edited, stamp = after[key]
        if (
            not event
            or not stamp
            or core.actual_time(event) != stamp
            or event["verdict"] != verdict
            or not event["legacy_record_id"]
            or entries[key]["record_id"] == event["legacy_record_id"]
        ):
            continue
        # Only suppress this exact generated entry, never later user edits or a tie.
        for old in history:
            if old["row_key"] != key or not older_only(
                store, sn, key, old["source_token"], token, decision=edited
            ):
                continue
            source = json.loads(old["snapshot"])
            if not edited and source.get("verdict") != verdict:
                continue
            if not edited and not str(source.get("actual_result", "")).startswith(
                str(core._row(event).get("actual_result") or "").split("…（摘要已截短）")[0]
                or "\x00"
            ):
                continue
            prefix = "motion-history:" + cid + ":"
            store.db.execute(
                "INSERT OR REPLACE INTO ledger_meta VALUES(?,?)",
                (prefix + entries[key]["record_id"], event["legacy_record_id"]),
            )
            break


def sync_walking_scope(rows):
    """Export the same scoped result the operator sees, at the actual walk time."""
    from .factory_bridge import RUNNING_NOT_APPLICABLE_NOTE, running_not_applicable
    from .factory_result_summary import _motion_description
    from .robot_result_sync import _entry

    parent, walk, run = (rows[k] for k in ("SYS-010", "SYS-010/walking", "SYS-010/running"))
    if (
        not running_not_applicable(run)
        or run["_robot_inputs"]
        or parent["edited"]
        or parent["verdict"] not in ("通过", "不通过")
        or parent["verdict"] != walk["verdict"]
        or parent["source_kind"] != "ros2"
    ):
        return
    stamp = walk["_tested_at"]
    w = walk["_robot_candidate"] or walk.get("_motion_summary")
    r = run["_robot_candidate"] or run.get("_motion_summary")
    if not stamp or stamp != parent["_tested_at"] or not w or not r:
        return
    measured, decision = w["row"], r["row"]
    if (
        measured["source_kind"] != "ros2"
        or decision["source_kind"] != "human"
        or any(measured[k] != decision[k] for k in ("robot_id", "sample_id", "model_dof"))
    ):
        return
    matches = [s for s in _segments(walk["_robot_inputs"]) if utc_time(s["ended_at"]) == stamp]
    if (
        len(matches) != 1
        or matches[0]["state"] != "sealed"
        or matches[0]["summary"]["error"]
        or matches[0]["robot_id"] != measured["robot_id"]
        or utc_time(matches[0]["started_at"]) != utc_time(measured.get("started_at"))
    ):
        return
    # A later retrieval of older segments must not change the identity of this conclusion.
    last = matches[0]
    description = _motion_description([last], {last["segment_id"]: last["summary"]})
    # Keep the reason even if the legacy protocol truncates long descriptions.
    content = dict(
        parent,
        tested_at=stamp.isoformat(),
        station_id=decision.get("station_id", ""),
        notes=RUNNING_NOT_APPLICABLE_NOTE,
        actual_result="行走：" + description + "\n" + RUNNING_NOT_APPLICABLE_NOTE,
    )
    parent["_robot_candidate"] = _entry(
        measured["sample_id"],
        measured["robot_id"],
        measured["model_dof"],
        content,
        max(utc_time(w["observed_at"]), utc_time(r["observed_at"])),
    )


def scoped_parent(entry):
    from .factory_bridge import RUNNING_NOT_APPLICABLE_NOTE

    return (
        entry["row_key"] == "SYS-010" and entry["row"].get("notes") == RUNNING_NOT_APPLICABLE_NOTE
    )


def matches_children(entry, events, states):
    """Never resolve an ambiguous or superseded pair just from a local form."""
    from . import factory_ledger as core
    from .factory_bridge import running_not_applicable

    by_id = {e["event_id"]: e for e in events}

    def head(key):
        return by_id.get(states.get(key, {}).get("head"))

    walk, run = head("SYS-010/walking"), head("SYS-010/running")
    current = states.get("SYS-010")
    if current and current["status"] == "冲突":
        return False
    if not walk or not run or not walk["summary"] or not run["summary"]:
        return False
    wr, rr, row = core._row(walk), core._row(run), entry["row"]
    return (
        walk["verdict"] == row["verdict"]
        and core.actual_time(walk) == core.entry_time(entry)
        and run["kind"] == "manual"
        and rr.get("case_code") == "SYS-010"
        and rr.get("level") == "子项"
        and rr.get("verdict") == "不适用"
        and running_not_applicable(rr)
        and all(
            wr.get(k) == rr.get(k) == row.get(k) for k in ("robot_id", "sample_id", "model_dof")
        )
    )
