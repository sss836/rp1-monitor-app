"""Installation provenance. An import, reconnect or review never records an acquisition."""

import json

from . import factory_ledger as core

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_acquisition(
    sample TEXT, cycle TEXT, code TEXT, reference TEXT, instance TEXT NOT NULL,
    PRIMARY KEY(sample,cycle,code,reference));
CREATE TABLE IF NOT EXISTS ledger_restored(
    sample TEXT, cycle TEXT, source_token TEXT, PRIMARY KEY(sample,cycle,source_token));
"""


def record(store, sn, robot, code, reference):
    from . import ledger_sync

    # Called from the acquisition's SQLite transaction. Never run executescript here.
    if not store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='ledger_acquisition'"
    ).fetchone():
        return
    identity = ledger_sync.robot_archive(store, sn) or {}
    tag = core.instance_tag(sn, identity)
    if tag and identity["robot_id"] == robot:
        cid = ledger_sync.current_cycle(store, sn)[0]
        store.db.execute(
            "INSERT OR IGNORE INTO ledger_acquisition VALUES(?,?,?,?,?)",
            (sn, cid, code, reference, tag),
        )


def acquisitions(store, sn, cid):
    with store.lock:
        if not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='ledger_acquisition'"
        ).fetchone():
            return []
        return [
            dict(r)
            for r in store.db.execute(
                "SELECT code,reference,instance FROM ledger_acquisition WHERE sample=? AND cycle=? ORDER BY code,reference",
                (sn, cid),
            )
        ]


def import_tags(store, sn, cid, documents):
    for doc in documents:
        for row in doc.get("acquisitions", []):
            table = {
                "SYS-001": "board_assessments",
                "SYS-014": "wifi_tests",
                "SYS-015": "wifi_tests",
            }[row["code"]]
            if (
                not core.HEX64.fullmatch(row["instance"])
                or not core.HEX64.fullmatch(row["reference"])
                or not any(r["sha256"] == row["reference"] for r in doc["tables"][table])
            ):
                raise ValueError("刷机来源缺少对应原件")
            args = sn, cid, row["code"], row["reference"]
            prior = store.db.execute(
                "SELECT instance FROM ledger_acquisition WHERE sample=? AND cycle=? "
                "AND code=? AND reference=?",
                args,
            ).fetchone()
            if prior and prior[0] != row["instance"]:
                raise ValueError("同一原件对应不同系统实例，请核对")
            store.db.execute(
                "INSERT OR IGNORE INTO ledger_acquisition VALUES(?,?,?,?,?)",
                (*args, row["instance"]),
            )


def current_references(store, sn, cid, tag):
    from . import ledger_sync

    if not tag:
        return set()
    with store.lock:
        current = {r["reference"] for r in acquisitions(store, sn, cid) if r["instance"] == tag}
        if cid != sn + "#1":
            return current
        identity = ledger_sync.robot_archive(store, sn)
        if core.instance_tag(sn, identity) != tag:
            return current
        for (source,) in store.db.execute(
            "SELECT source FROM sn_corrections WHERE target=? AND robot_id=?",
            (sn, identity["robot_id"]),
        ):
            expected = core.instance_tag(source, identity)
            current.update(r["reference"] for r in acquisitions(store, source, source + "#1")
                           if r["instance"] == expected)
        return current


def describe(store, state, records):
    sn, cid = state["sn"], state["cycle_id"]
    tag = state.get("reimage_instance")
    if not tag:
        return
    current = current_references(store, sn, cid, tag)
    wifi = next((e["record"] for e in records if e["record"]["code"] == "SYS-014"), {})
    required = []
    if state.get("board_batch") not in current:
        required.append("SYS-001 基础自检")
    if (
        state["wireless_review"]["scope"] != "matched"
        or wifi.get("measurement_id") not in current
        or wifi.get("verdict") not in ("通过", "不通过")
    ):
        required.append("SYS-014 Wi-Fi")
    state["retest"] = required
    state["reimage_notice"] = (
        "已识别刷机或主控变更，需补测 " + "、".join(required)
        if required
        else "已识别刷机或主控变更，本次自检和 Wi-Fi 已实测，请核对结论"
    )
    if required:
        state["reimage_blocker"] = state["reimage_notice"]
    elif any(
        r["row_key"] == "SYS-001" and r["original"] not in ("通过", "不通过") for r in state["rows"]
    ):
        state["reimage_blocker"] = "请复核本次 SYS-001 结论"


def labels(store, sn, rows):
    from . import ledger_sync

    with store.lock:
        if not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='ledger_restored'"
        ).fetchone():
            return {}
        cid = ledger_sync.current_cycle(store, sn)[0]
        restored = {
            r[0]
            for r in store.db.execute(
                "SELECT source_token FROM ledger_restored WHERE sample=? AND cycle=?", (sn, cid)
            )
        }
        tag = core.instance_tag(sn, ledger_sync.robot_archive(store, sn))
        current = current_references(store, sn, cid, tag)
        meta = store.db.execute(
            "SELECT value FROM ledger_meta WHERE key=?", ("projection:" + cid,)
        ).fetchone()
        changed = tag and meta and json.loads(meta[0]).get("reimage") == tag
        result = {}
        for row in rows:
            key = row["row_key"]
            if row.get("source_token") in restored:
                result[key] = "历史原件"
            if changed and row.get("board_batch"):
                result[key] = "刷机后实测" if row["board_batch"] in current else "历史自检，需补测"
        return result


def installation_source(store, sn, reference):
    from . import ledger_sync

    with store.lock:
        if not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='ledger_acquisition'"
        ).fetchone():
            return ""
        cid = ledger_sync.current_cycle(store, sn)[0]
        row = store.db.execute(
            "SELECT value FROM ledger_meta WHERE key=?", ("projection:" + cid,)
        ).fetchone()
        if not row:
            return ""
        tag = json.loads(row[0]).get("reimage")
        if not tag or tag != core.instance_tag(sn, ledger_sync.robot_archive(store, sn)):
            return ""
        if reference in current_references(store, sn, cid, tag):
            return "刷机后实测"
        return "历史或系统待核实"
