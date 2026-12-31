"""Installation provenance. An import, reconnect or review never records an acquisition."""

import json
from datetime import datetime, timezone

from . import factory_ledger as core
from . import image_retest

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_image_readings(
    sample TEXT NOT NULL, cycle TEXT NOT NULL, observed_at TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(sample,cycle,observed_at,payload));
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
        for item in doc.get("image_readings", ()):
            _insert(store, sn, cid, item)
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
            current.update(
                r["reference"]
                for r in acquisitions(store, source, source + "#1")
                if r["instance"] == expected
            )
        return current


def image_readings(store, sn, cid):
    with store.lock:
        if not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='ledger_image_readings'"
        ).fetchone():
            return []
        return [
            json.loads(row[0])
            for row in store.db.execute(
                "SELECT payload FROM ledger_image_readings WHERE sample=? AND cycle=? ORDER BY observed_at,payload",
                (sn, cid),
            )
        ]


def _insert(store, sn, cid, item):
    if (
        item.get("sn") != sn
        or item.get("cycle_id") != cid
        or not item.get("robot_id")
        or item.get("source_kind") != "ros2"
        or not image_retest.utc(item.get("at"))
        or not image_retest.version(item.get("environment"))
    ):
        raise ValueError("实测镜像版本或归属不一致")
    store.db.execute(
        "INSERT OR IGNORE INTO ledger_image_readings VALUES(?,?,?,?)",
        (sn, cid, item["at"], json.dumps(item, ensure_ascii=False, sort_keys=True)),
    )


def observe(store, sn, robot, environment):
    """Persist only verified version changes. A live read is never a self-test."""
    from . import ledger_sync

    version = image_retest.version(environment)
    if (
        not sn
        or not robot
        or not version
        or store.free_test
        or store.sn_domain(sn)["system"] != "MFG"
    ):
        return False
    with store.lock:
        identity = store.report_identity(sn)
        if identity and identity != {"robot_id": robot, "source_kind": "ros2"}:
            return False
        ledger_sync.ensure(store)
        cid, status, _ = ledger_sync.current_cycle(store, sn)
        if status == "CLOSED":
            return False
        latest = next(
            (
                item
                for item in reversed(image_readings(store, sn, cid))
                if item["robot_id"] == robot
            ),
            None,
        )
        if latest and image_retest.version(latest["environment"]) == version:
            return False
        env = {
            key: {k: environment[key][k] for k in ("BOARD", "VERSION", "REVISION")}
            for key in ("image", "runtime")
        }
        with store.db:
            _insert(
                store,
                sn,
                cid,
                dict(
                    sn=sn,
                    cycle_id=cid,
                    robot_id=robot,
                    source_kind="ros2",
                    environment=env,
                    at=datetime.now(timezone.utc).isoformat(),
                ),
            )
        return True


def policy(store, sn, batch, parameter):
    from . import ledger_sync

    with store.lock:
        identity = store.report_identity(sn)
        if not identity or identity["source_kind"] != "ros2":
            return None
        cid, _, opened = ledger_sync.current_cycle(store, sn)
        tables = dict(
            board_evidence=[
                dict(row)
                for row in store.db.execute(
                    "SELECT * FROM board_evidence WHERE sn=? AND plugin_id='RP002'", (sn,)
                )
            ],
            board_assessments=[
                dict(row)
                for row in store.db.execute(
                    "SELECT * FROM board_assessments WHERE sn=? AND sha256=?", (sn, batch)
                )
            ],
        )
        doc = dict(
            sn=sn, cycle_id=cid, tables=tables, image_readings=image_readings(store, sn, cid)
        )
    return image_retest.evaluate(
        sn,
        identity["robot_id"],
        [doc],
        batch,
        parameter,
        opened=image_retest.utc(opened),
        cutoff=datetime.now(timezone.utc),
    )


def describe(store, state, records):
    state.pop("reimage_blocker", None)
    state.pop("reimage_notice", None)
    state["retest"] = []
    rows = {row["row_key"]: row for row in state["rows"]}
    parameter = image_retest.parameter_time(rows.get("SYS-004", {}))
    try:
        change = policy(store, state["sn"], state.get("board_batch"), parameter)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        from .ledger_evidence import incident

        state["image_upgrade"] = None
        state["image_issue"] = incident("镜像原件校验失败，请核对原工位记录")
        state["problems"].append(state["image_issue"])
        return
    state["image_upgrade"] = change
    if not change:
        return
    names = {"SYS-001": "SYS-001 基础自检", "SYS-004": "SYS-004 电机参数"}
    required = [names[code] for code in change["required"]]
    state["retest"] = required
    prefix = f"实测镜像 {change['previous']} → {change['version']}"
    if required:
        state["reimage_blocker"] = prefix + "，需补测 " + "、".join(required)
    else:
        pending = [
            names[k] for k in names if rows.get(k, {}).get("original") not in ("通过", "不通过")
        ]
        if pending:
            state["reimage_blocker"] = prefix + "，请复核本次 " + "、".join(pending)
    state["reimage_notice"] = state.get(
        "reimage_blocker", prefix + "，已完成本版自检和电机参数测试"
    )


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
        by_key = {row["row_key"]: row for row in rows}
        change = None
        damaged = False
        if by_key.keys() & {"SYS-001", "SYS-004"}:
            try:
                change = policy(
                    store,
                    sn,
                    by_key.get("SYS-001", {}).get("board_batch"),
                    image_retest.parameter_time(by_key.get("SYS-004", {})),
                )
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                damaged = True
        result = {}
        for key, row in by_key.items():
            if row.get("source_token") in restored:
                result[key] = "历史原件"
            if change and key in ("SYS-001", "SYS-004"):
                result[key] = "镜像升级，需补测" if key in change["required"] else "本版实测"
            elif damaged and key in ("SYS-001", "SYS-004"):
                result[key] = "镜像证据待核对"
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
