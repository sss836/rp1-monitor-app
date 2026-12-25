"""Shared rules of the robot test ledger. Pure functions, no database or web framework.

The same rules run on the backend (rp1-system-test-factory
``backend/app/services/ledger_core.py``), on every desktop (this module) and, for hashing and
union only, inside the robot runtime (``collector_runtime._factory_ledger``). Keep the three
copies in step: the event hash and the projection must agree, otherwise two ends compute
different effective results for the same facts. ``tests/test_factory_ledger.py`` pins the hash
of a fixed event so a drift is caught.

Facts are immutable events addressed by the SHA-256 of their canonical JSON. Every end keeps
the union of the events it has seen; the effective verdict of each row is a deterministic
function of that union, so no end has to be "the" authority for facts. Only the final
submission (accepted by the backend against an exact ``basis_digest``) decides what the report
and the Feishu message show.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from .factory_test_catalog import BOARD_CASE_CODES

VERDICTS = ("通过", "不通过", "中断", "待复核", "不适用")
KINDS = ("measurement", "manual", "void")
# New snapshots distinguish missing evidence, retesting and review. Keep old snapshot labels readable.
OPEN_DISPLAYS = ("未测试", "需复测", "待复核")
LEGACY_PENDING = "待测试"
PASSING = frozenset({"通过", "不适用"})
HASHED = (
    "sn",
    "cycle_id",
    "row_key",
    "kind",
    "verdict",
    "hlc",
    "parents",
    "origin",
    "operator",
    "summary_sha256",
    "evidence",
    "legacy_record_id",
)
ROW_KEY = re.compile(r"^SYS-\d{3}(?:/[A-Za-z0-9_.\-]{1,64})?$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
CYCLE = re.compile(r"^(?P<sn>[A-Za-z0-9][A-Za-z0-9_.\-]{0,63})#(?P<n>[1-9][0-9]{0,3})$")
MAX_SUMMARY_BYTES = 64 * 1024
MAX_MOTOR_SUMMARY_BYTES = 2 * 1024**2
MAX_PARENTS = 32
MAX_EVIDENCE = 64
MAX_TEXT = 128
CONCURRENT_MEASUREMENTS = "实测时间相同或无法核实先后，测量结论不同，请核对原件或复测"
CONCURRENT_MANUAL = "实测时间相同或无法核实先后，结论不同，请核对原件或复测"


class LedgerError(ValueError):
    """An event or request that breaks a ledger rule. ``code`` is stable for clients."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cycle_id_for(sn, n=1):
    return f"{sn}#{int(n)}"


def parse_cycle(cycle_id):
    match = CYCLE.fullmatch(cycle_id or "")
    if not match:
        raise LedgerError("ledger_invalid_cycle", "测试轮次编号无效")
    return match["sn"], int(match["n"])


def compute_id(event) -> str:
    return sha256_hex(canonical({key: event[key] for key in HASHED}))


def _text(raw, key, *, required=False, limit=MAX_TEXT):
    value = raw.get(key, "")
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > limit or (required and not value):
        raise LedgerError("ledger_invalid_event", f"事件字段 {key} 无效")
    return value


def _ids(raw, key, limit):
    value = raw.get(key, [])
    if (
        not isinstance(value, (list, tuple))
        or len(value) > limit
        or not all(isinstance(item, str) and HEX64.fullmatch(item) for item in value)
        or len(set(value)) != len(value)
    ):
        raise LedgerError("ledger_invalid_event", f"事件字段 {key} 无效")
    return sorted(value)


def normalize(raw) -> dict:
    """Validate one wire event and return it in canonical form. The id must match the content."""
    if not isinstance(raw, dict):
        raise LedgerError("ledger_invalid_event", "事件格式无效")
    event = {
        "sn": _text(raw, "sn", required=True, limit=64),
        "cycle_id": _text(raw, "cycle_id", required=True, limit=70),
        "row_key": _text(raw, "row_key", required=True, limit=80),
        "kind": raw.get("kind"),
        "verdict": raw.get("verdict"),
        "origin": _text(raw, "origin", required=True),
        "operator": _text(raw, "operator"),
        "summary_sha256": _text(raw, "summary_sha256", limit=64),
        "legacy_record_id": _text(raw, "legacy_record_id"),
        "parents": _ids(raw, "parents", MAX_PARENTS),
        "evidence": _ids(raw, "evidence", MAX_EVIDENCE),
    }
    if not SN.fullmatch(event["sn"]) or parse_cycle(event["cycle_id"])[0] != event["sn"]:
        raise LedgerError("ledger_invalid_event", "事件的 SN 与测试轮次不一致")
    if not ROW_KEY.fullmatch(event["row_key"]):
        raise LedgerError("ledger_invalid_event", "事件的测试项目编号无效")
    hlc = raw.get("hlc")
    if (
        not isinstance(hlc, (list, tuple))
        or len(hlc) != 3
        or not all(isinstance(x, int) and not isinstance(x, bool) for x in hlc[:2])
        or not 0 <= hlc[0] < 2**53
        or not 0 <= hlc[1] < 2**31
        or not isinstance(hlc[2], str)
        or not 0 < len(hlc[2]) <= MAX_TEXT
    ):
        raise LedgerError("ledger_invalid_event", "事件时钟无效")
    event["hlc"] = [hlc[0], hlc[1], hlc[2]]
    if event["kind"] not in KINDS:
        raise LedgerError("ledger_invalid_event", "事件类型无效")
    if event["kind"] == "void":
        if event["verdict"] is not None or len(event["parents"]) != 1 or not event["operator"]:
            raise LedgerError("ledger_invalid_event", "作废事件必须只指向一条原事件并记录执行者")
    elif event["verdict"] not in VERDICTS:
        raise LedgerError("ledger_invalid_event", "事件结论无效；未测试不写入事件")
    if event["kind"] == "manual" and not event["operator"]:
        raise LedgerError("ledger_invalid_event", "人工结论必须记录执行者")
    if event["summary_sha256"] and not HEX64.fullmatch(event["summary_sha256"]):
        raise LedgerError("ledger_invalid_event", "摘要哈希无效")
    summary = raw.get("summary")
    if summary is not None:
        if not isinstance(summary, dict):
            raise LedgerError("ledger_invalid_event", "事件摘要必须是对象")
        body = canonical(summary)
        limit = MAX_MOTOR_SUMMARY_BYTES if event["row_key"] in {"SYS-003", "SYS-004"} else MAX_SUMMARY_BYTES
        if len(body) > limit or sha256_hex(body) != event["summary_sha256"]:
            raise LedgerError("ledger_summary_mismatch", "事件摘要与哈希不符或过大")
    event["event_id"] = compute_id(event)
    if raw.get("event_id") != event["event_id"]:
        raise LedgerError("ledger_integrity", "事件编号与内容不符")
    event["summary"] = summary
    return event


def make_event(**fields) -> dict:
    """Build a new event; fills summary_sha256 from summary and computes the id."""
    summary = fields.pop("summary", None)
    raw = {
        "operator": "",
        "legacy_record_id": "",
        "parents": [],
        "evidence": [],
        **fields,
        "summary_sha256": sha256_hex(canonical(summary)) if summary is not None else "",
    }
    raw["parents"] = sorted(raw["parents"])
    raw["evidence"] = sorted(raw["evidence"])
    raw["hlc"] = list(raw["hlc"])
    raw["event_id"] = compute_id(raw)
    raw["summary"] = summary
    return normalize(raw)


def merge(*sources) -> dict:
    """Union of event collections. None stands for an unreachable end and is skipped."""
    merged = {}
    for source in sources:
        for raw in source or ():
            event = normalize(raw)
            known = merged.get(event["event_id"])
            if known is None or (known["summary"] is None and event["summary"] is not None):
                merged[event["event_id"]] = event
    return merged


def hlc_key(event):
    return tuple(event["hlc"])


BOARD_ROWS = tuple("SYS-001/" + code for code in BOARD_CASE_CODES)
BOARD_GROUP = ("SYS-001", *BOARD_ROWS)


def board_issue(rows):
    """A passing parent must be supported by all 17 exact IDs in one assessment."""
    parent = rows.get("SYS-001", {})
    if parent.get("verdict") == "不适用":
        return "SYS-001 基础自检为必测项，不可标为不适用。"
    bad = {}
    for key in BOARD_ROWS:
        item = rows.get(key, {})
        verdict = item.get("verdict") or "未测试"
        if item.get("status", "有效") != "有效":
            verdict = item["status"]
        if verdict != "通过":
            bad.setdefault(verdict, []).append(key.split("/")[1])
    if bad:
        detail = "。".join(f"{len(ids)} 项{state}（{'、'.join(ids)}）" for state, ids in bad.items())
        return f"SYS-001 的 17 个子项须全部通过。{detail}。"
    batch = parent.get("board_batch")
    if (not isinstance(batch, str) or not HEX64.fullmatch(batch)
            or any(rows[key].get("board_batch") != batch for key in BOARD_ROWS)):
        return "SYS-001 无法确认 17 个子项来自同一批次，请取回完整原件或重新执行整轮自检。"
    return ""


def _matches_board_ref(event):
    if len(event["evidence"]) != 1:
        return False
    if event["summary"] is None:
        return bool(event["summary_sha256"])
    entry = event["summary"].get("entry", event["summary"])
    row = entry.get("row") if isinstance(entry, dict) else None
    return (isinstance(row, dict) and row.get("board_batch") == event["evidence"][0]
            and row.get("row_key") == event["row_key"] and row.get("sample_id") == event["sn"]
            and row.get("verdict") == event["verdict"])


def utc_time(value):
    """A missing or timezone-naive timestamp cannot order two workstations."""
    if isinstance(value, str) and len(value) <= 64:
        try:
            stamp = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc)
        except (OverflowError, ValueError):
            return None
    return None


def result_time(record):
    """Use the measurement inside the receipt before the time it was filed."""
    if isinstance(record, dict):
        for key in ("tested_at", "observed_at", "ended_at", "finished_at", "created_at", "saved_at"):
            if stamp := utc_time(record.get(key)):
                return stamp
    return None


def entry_time(entry):
    """Prefer the frozen workstation assessment, then the original result before any edit."""
    row = entry.get("row")
    if not isinstance(row, dict):
        return None
    if row.get("row_key") in BOARD_GROUP and row.get("board_batch"):
        return utc_time(row.get("board_assessed_at"))
    return utc_time(row.get("tested_at", entry.get("observed_at")))


def actual_time(event):
    summary = event.get("summary") or {}
    entry = summary.get("entry", summary)
    row = entry.get("row") if isinstance(entry, dict) else None
    if (not isinstance(row, dict) or row.get("sample_id") != event["sn"]
            or row.get("row_key") != event["row_key"] or row.get("verdict") != event["verdict"]
            or entry.get("row_key", event["row_key"]) != event["row_key"]):
        return None
    if event["row_key"] in BOARD_GROUP and row.get("board_batch") and event["evidence"] != [row["board_batch"]]:
        return None
    return entry_time(entry)



def _row(event):
    data = event.get("summary") or {}
    entry = data.get("entry", data)
    row = entry.get("row") if isinstance(entry, dict) else None
    return row if isinstance(row, dict) else {}


def _invalid_identity(e, robot):
    row = _row(e)
    return (any(row.get(k) and row[k] != e["sn"] for k in ("sample_id", "sn"))
            or row.get("row_key", e["row_key"]) != e["row_key"]
            or row.get("verdict", e["verdict"]) != e["verdict"]
            or (robot and row.get("robot_id") and robot != row["robot_id"])
            or (e["row_key"] in BOARD_GROUP and row.get("board_batch") and not _matches_board_ref(e))
            or (e["row_key"] in BOARD_ROWS and row.get("source_id", e["row_key"][8:]) != e["row_key"][8:]))


def _latest_results(live):
    """An edge can resolve the same test. It cannot conceal a later or unread test."""
    by_id = {e["event_id"]: e for e in live}
    times = {e["event_id"]: actual_time(e) for e in live}
    latest = max((v for v in times.values() if v is not None), default=None)
    missing = {e["event_id"] for e in live if e["summary_sha256"] and e["summary"] is None}
    superseded = set()
    for e in live:
        stamp = times[e["event_id"]]
        for p in e["parents"]:
            if p in missing or e["event_id"] in missing:
                continue
            prior = by_id.get(p)
            if (prior and stamp is not None and stamp == times[p] and e["kind"] == "measurement"
                    and prior["verdict"] in ("不通过", "中断") and e["verdict"] in PASSING):
                continue
            if stamp == times.get(p) or (stamp and times.get(p) and stamp > times[p]):
                superseded.add(p)
    # A stable ID only breaks ties between equivalent copies, never between distinct tests.
    return sorted((e for e in live if times[e["event_id"]] in (None, latest)
                   and e["event_id"] not in superseded), key=lambda e: e["event_id"])


def _observed(event):
    entry = (event["summary"] or {}).get("entry")
    return entry.get("observed_at") if isinstance(entry,dict) else None


def _complete_motor_copies(frontier):
    """Only the exact old lossy encoding of the very same receipt can be superseded."""
    if len(frontier) < 2 or frontier[0]["row_key"] not in ("SYS-003", "SYS-004"):
        return frontier
    copies = set()
    for event in frontier:
        entry = (event["summary"] or {}).get("entry")
        if not isinstance(entry, dict) or not actual_time(event):
            continue
        short = dict(entry["row"])
        for key, value in entry["row"].items():
            limit = 4000 if key in {"actual_result", "criterion", "notes", "soc_summary"} else 256
            if isinstance(value, str) and len(value) > limit:
                short[key] = value[:limit - 10] + "…（摘要已截短）"
        if short != entry["row"]:
            copies.add(canonical([entry.get("observed_at"), short]))
    return [e for e in frontier if canonical([_observed(e),
                                              _row(e)]) not in copies]


def _ambiguous(frontier):
    if len(frontier) < 2 or frontier[0]["row_key"] == "SYS-001/deploy-version":
        return False
    if any(e["summary_sha256"] and e["summary"] is None for e in frontier):
        return True
    return len({(e["summary_sha256"], tuple(e["evidence"])) for e in frontier}) > 1


def selection_digest(states):
    return sha256_hex(canonical({k: [s["head"], s["status"], s["verdict"], s.get("board_batch")]
                                  for k, s in states.items()}))


def project(events, cycle_id, *, reviewed=(), robot=None, strict=False) -> dict:
    """Project only checked events. Reviewed IDs come from trusted evidence, never the wire."""
    rows = {}
    for event in merge(e for e in events if e["cycle_id"] == cycle_id).values():
        rows.setdefault(event["row_key"], []).append(event)
    states = {}
    for row_key, items in sorted(rows.items()):
        voided = {e["parents"][0] for e in items if e["kind"] == "void"}
        live = [e for e in items if e["kind"] != "void" and e["event_id"] not in voided]
        robots = {r for e in live if isinstance((r := _row(e).get("robot_id")), str) and r}
        invalid = len(robots) > 1 or any(_invalid_identity(e, robot) for e in live)
        frontier = sorted(live, key=lambda e: e["event_id"]) if invalid else _latest_results(live)
        if not invalid:
            frontier = _complete_motor_copies(frontier)
        unread = strict and row_key != "SYS-001/deploy-version" and any(
            (e["summary_sha256"] and e["summary"] is None)
            or (_row(e).get("robot_id") and _row(e).get("sample_id") and actual_time(e) is None)
            for e in frontier)
        if reviewed and not invalid and row_key == "SYS-001":
            decision = [e for e in frontier if e["event_id"] in reviewed]
            if (len(decision) == 1 and all(e["evidence"] == decision[0]["evidence"]
                    and actual_time(e) == actual_time(decision[0])
                    and (e in decision or e["verdict"] == "待复核") for e in frontier)):
                frontier = decision
        state = {
            "row_key": row_key,
            "status": "未测试",
            "verdict": None,
            "head": None,
            "frontier": [e["event_id"] for e in frontier],
            "warning": "",
            "kind": None,
            "hlc": None,
            "origin": None,
        }
        if frontier:
            head = frontier[-1]
            if row_key in BOARD_GROUP:
                # The evidence pointer is part of the immutable event ID, even in hash-only pulls.
                refs = {tuple(e["evidence"]) for e in frontier}
                if len(refs) == 1 and len(head["evidence"]) == 1 and all(_matches_board_ref(e) for e in frontier):
                    state["board_batch"] = head["evidence"][0]
            verdicts = {e["verdict"] for e in frontier}
            if len(verdicts) == 1 and not invalid and not unread and not _ambiguous(frontier):
                state.update(
                    status="有效",
                    verdict=head["verdict"],
                    head=head["event_id"],
                    kind=head["kind"],
                    hlc=list(head["hlc"]),
                    origin=head["origin"],
                )
            else:
                automatic = all(e["kind"] == "measurement" for e in frontier)
                state.update(status="冲突", warning=CONCURRENT_MEASUREMENTS if automatic else CONCURRENT_MANUAL)
                if invalid:
                    state["warning"] = "机器人、项目或证据身份不一致，请核对原件"
                elif unread:
                    state["warning"] = "缺少可核验的实测时间或摘要，请取回原件"
                elif len(verdicts) == 1:
                    state["warning"] = "实测时间相同或缺失，明细不同，请核对原件"
        states[row_key] = state
    # Never fill an interrupted batch with older passing child rows.
    by_id = {e["event_id"]: e for k in BOARD_GROUP for e in rows.get(k, ())}
    parent = states.get("SYS-001", {})
    batch = parent.get("board_batch")
    anchor = by_id.get(parent.get("head"))
    if batch and anchor and (stamp := actual_time(anchor)):
        for key in BOARD_ROWS:
            child = states.get(key, {})
            selected = by_id.get(child.get("head"))
            if selected and (child_time := actual_time(selected)):
                if child_time < stamp and child.get("board_batch") != batch:
                    # Keep the lineage for a subsequent real test, never its measured values.
                    child.update(status="未测试", verdict=None, head=None, kind=None, hlc=None, origin=None)
                    child.pop("board_batch", None)
                elif child_time != stamp:
                    # A newer partial batch cannot silently keep any child of the old batch.
                    if child_time > stamp:
                        parent.update(status="冲突", head=None, verdict=None,
                                      warning="新自检缺少同批次主项，请取回完整原件")
                    else:
                        child.pop("board_batch", None)
    return states


def head_ids(state):
    # A new decision supersedes every concurrent result the operator has seen,
    # even when several of those heads happened to have the same verdict.
    return list(state["frontier"])


def basis_digest(events, cycle_id) -> str:
    return sha256_hex(canonical(sorted(e["event_id"] for e in events if e["cycle_id"] == cycle_id)))


def instance_tag(sn, identity):
    fields = [(identity or {}).get(k) for k in ("robot_id", "hw_fingerprint", "os_instance_id")]
    return sha256_hex(canonical([sn, *fields])) if all(fields) else None


def identity_digest(identity):
    """Guard only the immutable identifiers, never timestamps or user details."""
    fields = ("robot_id", "archive_id", "hw_fingerprint", "os_instance_id")
    return sha256_hex(canonical({key: (identity or {}).get(key) or None for key in fields}))


def catalog_digest(model, catalog):
    return sha256_hex(canonical([model, [[item["row_key"], item["applicable"]] for item in catalog]]))


def applicable(case_code, model):
    """Model rules already enforced by the desktop: 28-axis has no UFO stunt, 24-axis no dexhand."""
    if model == "28轴" and case_code == "SYS-011":
        return False
    if model == "24轴" and case_code == "SYS-013":
        return False
    return True


def catalog_for(project_rows, model):
    """project_rows: iterable of (case_code, name) for project-level rows, in report order."""
    return [
        {"row_key": code, "name": name, "applicable": applicable(code, model)}
        for code, name in project_rows
    ]


def readiness(catalog, states) -> dict:
    """Hard blockers stop a final submission; pending rows only need the executor's acknowledgement."""
    hard, pending = [], []
    for item in catalog:
        state = states.get(item["row_key"])
        if state and state["status"] == "冲突":
            hard.append({"row_key": item["row_key"], "name": item["name"], "reason": state["warning"]})
            continue
        if not item["applicable"]:
            continue
        verdict = state["verdict"] if state and state["status"] == "有效" else "未测试"
        if item["row_key"] == "SYS-001" and verdict in PASSING and (reason := board_issue(states)):
            hard.append({"row_key": "SYS-001", "name": item["name"], "reason": reason})
        elif verdict not in PASSING:
            pending.append({"row_key": item["row_key"], "name": item["name"], "verdict": verdict})
    # Subitem conflicts block as well; they would otherwise hide behind a parent verdict.
    listed = {item["row_key"] for item in catalog}
    for row_key, state in sorted(states.items()):
        if row_key not in listed and state["status"] == "冲突":
            hard.append({"row_key": row_key, "name": row_key, "reason": state["warning"]})
    return {"hard_blockers": hard, "pending": pending}


def display_verdict(item, state):
    """Report wording only. The original verdict is kept next to it in every snapshot."""
    verdict = state["verdict"] if state and state["status"] == "有效" else "未测试"
    if state and state["status"] == "冲突":
        return "待裁决"  # preview only: check_final_submission blocks unresolved conflicts
    if not item["applicable"] or verdict == "不适用":
        return "通过（不适用）"
    if verdict in ("不通过", "中断"):
        return "需复测"
    return verdict


def report_lines(catalog, states):
    lines = []
    for item in catalog:
        state = states.get(item["row_key"])
        original = state["verdict"] if state and state["status"] == "有效" else "未测试"
        if state and state["status"] == "冲突":
            original = "冲突"
        invalid = item["row_key"] == "SYS-001" and original in PASSING and board_issue(states)
        lines.append(
            {
                "row_key": item["row_key"],
                "name": item["name"],
                "applicable": item["applicable"],
                "display": "待复核" if invalid else display_verdict(item, state),
                "original": original,
                "head": state["head"] if state else None,
            }
        )
    overall = "部分功能待测试" if any(line["display"] not in ("通过", "通过（不适用）") for line in lines) else "通过"
    return lines, overall


def check_final_submission(events, cycle_id, *, basis, catalog, acknowledged, reviewed=(), robot=None, strict=False):
    """Raise LedgerError unless the client saw exactly these events and acknowledged every pending row."""
    events = list(events)
    current = basis_digest(events, cycle_id)
    if basis != current:
        raise LedgerError("ledger_basis_stale", "平台已有本机未同步的记录，请先同步再提交")
    states = project(events, cycle_id, reviewed=reviewed, robot=robot, strict=strict)
    ready = readiness(catalog, states)
    if ready["hard_blockers"]:
        raise LedgerError("ledger_conflict", ready["hard_blockers"][0]["reason"])
    pending = {row["row_key"] for row in ready["pending"]}
    if pending != set(acknowledged):
        raise LedgerError("ledger_ack_mismatch", "确认的待测试项目与平台计算结果不一致，请重新确认")
    return states, ready
