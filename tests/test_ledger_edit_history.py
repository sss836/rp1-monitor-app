"""Offline history recovery. All identities, measurements and times are synthetic."""

import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
from test_ledger_sync import SN

from rp1_monitor import factory_traceability as trace
from rp1_monitor import ledger_edit_history as proof
from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor import robot_result_sync as robot
from rp1_monitor.factory_result_summary import EDITABLE_FIELDS
from rp1_monitor.factory_store import FactoryStore

CID = SN + "#1"
ROBOT = "RP-1"
MOTION = "SYS-011"
BOARD = "SYS-001/RP022"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def stamp(minute):
    return (START + timedelta(minutes=minute)).isoformat()


def digest(data):
    return evidence.digest(trace.encoded(data).encode())


def motion(store, i):
    segment = dict(
        sn=SN,
        robot_id=ROBOT,
        segment_id=str(i),
        source_kind="ros2",
        test_type="stunt",
        started_at=stamp(10 * i),
        ended_at=stamp(10 * i + 1),
        state="sealed",
        sha256=str(i) * 64,
    )
    store.db.execute(
        "INSERT INTO segments VALUES (?,?,?,?,?)",
        (str(i), SN, 1, trace.encoded(segment), stamp(100)),
    )
    return dict(segment, summary=dict(error=""))


def board(store, i):
    raw = dict(robot_id=ROBOT, source_kind="ros2", created_at=stamp(10 * i), report_id=str(i))
    assessment = dict(inputs={"RP022": digest(raw)}, batch_id=str(i))
    batch = digest(assessment)
    assessed = stamp(10 * i + 1)
    store.db.execute(
        "INSERT INTO board_evidence(sn,plugin_id,report_id,sha256,payload) VALUES (?,?,?,?,?)",
        (SN, "RP022", str(i), digest(raw), trace.encoded(raw)),
    )
    store.db.execute(
        "INSERT INTO board_assessments(sn,sha256,payload) VALUES (?,?,?)",
        (SN, batch, trace.encoded(dict(assessment, assessed_at=assessed))),
    )
    return dict(
        board_batch=batch,
        board_assessed_at=assessed,
        source_id="RP022",
        evidence_inputs=[raw, dict(summary="test"), {}],
        actual_result=f"reading #{i}",
    )


def build(store, key, *, local=False):
    events, groups = [], []
    segs = []
    for i in range(1, 3 if key == MOTION else 4):
        src = {k: "" for k in EDITABLE_FIELDS}
        src.update(
            sample_id=SN,
            row_key=key,
            model="24轴",
            source_kind="ros2",
            criterion="rule",
            criterion_source="policy",
            verdict="待复核",
            record_id=f"local-{i}",
        )
        if key == MOTION:
            segs.append(motion(store, i))
            src.update(
                evidence_inputs=[list(segs), None],
                actual_result="same" * 1200 + str(i),
                started_at=segs[-1]["started_at"],
                ended_at=segs[-1]["ended_at"],
            )
        else:
            src.update(board(store, i))
        parts = [SN, key, 24, "ros2", src["evidence_inputs"], "rule", "policy"]
        if key == BOARD:
            parts.append(src["board_batch"])
        token = digest(parts)
        src.update(source_token=token)
        trace.remember_source(store.db, SN, src)
        if i <= 2:
            clock = START + timedelta(minutes=10 * i + 2)
            before = {k: src[k] for k in EDITABLE_FIELDS}
            after = dict(before, verdict="通过", notes="inspected " + str(i))
            identity = dict(sn=SN, row_key=key, source_token=token)
            groups.append(
                dict(
                    report_edits=[dict(identity, fields=trace.encoded(after))],
                    report_source_history=[dict(identity, snapshot=trace.encoded(src))],
                    report_edit_history=[
                        dict(
                            identity,
                            origin="local_edit",
                            changed_at=clock.isoformat(),
                            before_json=trace.encoded(before),
                            after_json=trace.encoded(after),
                        )
                    ],
                )
            )
            result = dict(src, **after)
            if key == MOTION:
                result["tested_at"] = src["ended_at"]
        else:
            clock = START + timedelta(minutes=10 * i)
            result = src
            parent = robot._entry(
                SN, ROBOT, 24, dict(result, row_key="SYS-001", source_id=""), clock
            )
            events.append(ledger.from_v1(parent, CID))
        entry = robot._entry(SN, ROBOT, 24, result, clock)
        events.append(ledger.from_v1(entry, CID))
    ledger.save_events(store, events, on_backend=True)
    store.db.execute(
        "INSERT INTO robot_result_cache VALUES (?,?,?,?,?)",
        (SN, key, entry["observed_at"], entry["record_id"], trace.encoded(entry)),
    )
    measured = evidence.digest(("robot:" + entry["record_id"]).encode())
    if key == MOTION:
        measured = digest([measured, [[m["segment_id"], m["sha256"]] for m in segs]])
        trace.remember_source(
            store.db, SN, dict(src, evidence_inputs=[segs, entry], source_token=measured)
        )
    elif local:
        measured = token
    return groups, events, measured


@pytest.fixture
def station(tmp_path):
    with closing(FactoryStore(tmp_path / "history")) as store:
        ledger.ensure(store)
        store.set_model_dof(SN, 24)
        ledger.remember_cycle(store, SN, CID, "OPEN")
        yield store


@pytest.mark.parametrize("key,local", [(MOTION, False), (BOARD, False), (BOARD, True)])
def test_unambiguous_history_keeps_current_receipt_and_does_not_replay_edits(
    station, monkeypatch, key, local
):
    groups, events, measured = build(station, key, local=local)
    versions = [g["report_edits"][0] for g in groups]
    if key == MOTION:
        assert len({e["summary"]["entry"]["row"]["actual_result"] for e in events}) == 1
        assert len({json.loads(r["fields"])["actual_result"] for r in versions}) == 2
    monkeypatch.setattr(
        station, "report_rows", lambda _: [dict(row_key=key, source_token=measured)]
    )
    for order in (groups, groups[::-1], groups + groups):
        warnings = []
        assert not evidence._matching_edits(station, SN, CID, versions, warnings, order)
        assert not warnings
    assert ledger.core.merge(ledger.local_events(station, SN, CID)) == ledger.core.merge(events)
    assert not station.db.execute("SELECT 1 FROM report_edits").fetchone()
    # An unrelated local form is never overwritten or acknowledged as history.
    station.db.execute(
        "INSERT INTO report_edits(sn,row_key,source_token,fields) VALUES(?,?,?,?)",
        (SN, key, "unknown", "{}"),
    )
    warnings = []
    assert not evidence._matching_edits(station, SN, CID, versions, warnings, groups)
    assert len(warnings) == 1 and key in warnings[0]


@pytest.mark.parametrize("key", [MOTION, BOARD])
@pytest.mark.parametrize(
    "defect",
    [
        "missing_audit",
        "missing_source",
        "tamper",
        "prefix",
        "wrong_robot",
        "wrong_cycle_receipt",
        "unconfirmed",
        "local_only",
        "stale_time",
        "ambiguous",
        "duplicate_edit",
        "other_model",
        "unsourced",
        "clock",
        "unknown",
        "missing_cache",
        "changed_source",
    ],
)
def test_real_conflicts_still_require_review(station, key, defect):
    groups, events, token = build(station, key)
    versions = [g["report_edits"][0] for g in groups]
    head = events[-1]
    states = ledger.core.project(events, CID)
    if defect == "missing_audit":
        groups[0]["report_edit_history"].clear()
    if defect == "missing_source":
        groups[0]["report_source_history"].clear()
    if defect == "tamper":
        groups[1]["report_edit_history"][0]["after_json"] = "{}"
    if defect == "prefix":
        edited = json.loads(versions[1]["fields"])
        edited["actual_result"] += "different suffix"
        versions[1]["fields"] = groups[1]["report_edit_history"][0]["after_json"] = trace.encoded(
            edited
        )
    if defect == "wrong_robot":
        head["summary"]["entry"]["row"]["robot_id"] = "RP-2"
    if defect == "wrong_cycle_receipt":
        head["summary"]["entry"]["row"]["sample_id"] = "OTHER"
    if defect == "unconfirmed":
        station.db.execute("UPDATE ledger_events SET on_backend=0")
    if defect == "local_only":
        states[key]["frontier"].append("local")
    if defect == "stale_time":
        groups[1]["report_edit_history"][0]["changed_at"] = stamp(200)
    if defect == "ambiguous":
        states[key]["status"] = "冲突"
    if defect == "duplicate_edit":
        versions.append(versions[0])
    if defect == "other_model":
        head["summary"]["entry"]["row"]["model_dof"] = 28
    if defect == "unsourced":
        head["summary"] = None
    if defect == "clock":
        groups[0]["report_edit_history"][0]["changed_at"] = "2026-01-01T00:12:00"
    if defect == "unknown":
        token = "x" * 64
    if defect == "missing_cache":
        station.db.execute("DELETE FROM robot_result_cache")
    if defect == "changed_source":
        ref = groups[0]["report_source_history"][0]
        src = json.loads(ref["snapshot"])
        src["evidence_inputs"][0] = []
        ref["snapshot"] = trace.encoded(src)
    assert not proof.accounted_edits(
        station, SN, key, versions, states, {e["event_id"]: e for e in events}, token, groups
    )


@pytest.mark.parametrize(
    "change", ["extra_segment", "unknown_batch", "parent_mismatch", "other_batch", "later_segment"]
)
def test_unresolved_bodies_are_not_ranked_by_dates_alone(station, change):
    key = MOTION if "segment" in change else BOARD
    groups, events, token = build(station, key)
    states = ledger.core.project(events, CID)
    if change == "unknown_batch":
        states["SYS-001"].pop("board_batch")
    if change == "parent_mismatch":
        states["SYS-001"]["board_batch"] = "f" * 64
    if change == "other_batch":
        states["SYS-001"]["status"] = "冲突"
    if change == "later_segment":
        motion(station, 4)
    if change == "extra_segment":
        current = json.loads(
            station.db.execute("SELECT manifest FROM segments WHERE segment_id='2'").fetchone()[0]
        )
        station.db.execute(
            "INSERT INTO segments VALUES (?,?,?,?,?)",
            ("x", SN, 1, trace.encoded(dict(current, segment_id="x")), stamp(100)),
        )
    assert not proof.accounted_edits(
        station,
        SN,
        key,
        [g["report_edits"][0] for g in groups],
        states,
        {e["event_id"]: e for e in events},
        token,
        groups,
    )


@pytest.mark.parametrize("state", ["OPEN", "SUBMITTED", "CLOSED"])
def test_manual_restore_has_verified_event_bodies_before_any_edit_matching(
    tmp_path, monkeypatch, state
):
    import base64

    from fakes.fake_ledger import LedgerPlatform

    platform = LedgerPlatform()
    with closing(FactoryStore(tmp_path / "old")) as source:
        source.set_model_dof(SN, 28)
        ledger.ensure(source)
        measurement = robot._entry(
            SN,
            ROBOT,
            28,
            dict(
                row_key="SYS-002", source_kind="human", verdict="不通过", actual_result="no light"
            ),
            START,
        )
        ledger.record_entries(source, SN, [measurement], origin="A", operator="A")
        ledger.sync_backend(source, platform, SN)
        manifest, blocks = evidence.prepare(source, SN, CID, tmp_path)
    platform.cycle["state"] = state
    original = platform.call

    def request(method, path, **kwargs):
        assert method == "GET"
        if path.endswith("/backup"):
            return {
                "items": [
                    dict(manifest=manifest, fingerprint=evidence.digest(evidence.encode(manifest)))
                ]
            }
        if "/files/" in path:
            sha, block = path.split("/")[-2:]
            item = next(f for f in manifest["files"] if f["sha256"] == sha)
            p, offset = blocks[item["parts"][int(block)]]
            data = p.read_bytes()[offset : offset + evidence.BLOCK]
            return dict(data=base64.b64encode(data))
        return original(method, path, **kwargs)

    monkeypatch.setattr(platform, "call", request)
    merge = evidence.merge
    calls = []

    def verify(store, sn, *args, **kwargs):
        (stored,) = ledger.local_events(store, SN, CID)
        assert stored["summary"]["entry"] == measurement
        calls.append(stored["event_id"])
        return merge(store, sn, *args, **kwargs)

    monkeypatch.setattr(evidence, "merge", verify)
    with closing(FactoryStore(tmp_path / "new")) as dest:
        result = evidence.restore(dest, platform, SN, 1, "B")
        assert result["missing_summaries"] == 0
        assert len(calls) == 1 and not platform.submissions
        if state == "CLOSED":
            assert result["history_path"] and not ledger.local_events(dest, SN, CID)
