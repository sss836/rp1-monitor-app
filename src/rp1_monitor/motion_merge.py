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
