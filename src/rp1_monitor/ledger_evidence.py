"""Portable, immutable per-SN evidence. Never transfer a workstation DB or its settings."""

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import UUID

from . import ledger_sync as ledger
from .factory_motion_report import motion_report
from .factory_store import _open_evidence
from .logging_setup import new_incident
from .motion_sync import MotionSync

BLOCK = 512 * 1024
# Tables are local constants. Never use SQL identifiers supplied by a backup.
TABLES = """sn_models manual_sample_origin board_snapshots board_evidence board_assessments
calibration_checks light_observations calibration_confirmations wifi_tests dexhand_checks
estop_pairing_checks functional_checks soc_observations segments attachments results
report_source_history report_edit_history robot_result_cache report_edits""".split()
KEYS = dict(
    segments="segment_id",
    attachments="attachment_id",
    results="result_id",
    dexhand_checks="id",
    soc_observations="observation_id",
    robot_result_cache="row_key",
    report_edits="row_key",
    robot_sample_binding="sample_id",
    sn_models="sn",
    board_snapshots="sn",
    manual_sample_origin="sn",
    dexhand_capture_hashes="capture_id",
)
HEX = re.compile("[0-9a-f]{64}")


def encode(data):
    return json.dumps(
        data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def incident(message):
    uid = new_incident()
    logging.getLogger("rp1.factory").exception("ledger.evidence", extra={"incident": uid})
    return f"{message}（诊断编号 {uid}）"


def base(sn, n):
    return ledger.BASE + quote(sn, safe="") + f"/cycles/{n}/backup"


def search(client, term):
    return client.call("GET", ledger.BASE + "backup/search?" + urlencode({"term": term.strip()}))


def items(store, sn):
    # A single SQLite read transaction. All linked files are immutable once imported.
    with store.lock, store.db:
        store.db.execute("BEGIN")
        return read_rows(store, sn)


def read_rows(store, sn):
    rows = {}
    for t in TABLES:
        rows[t] = [
            dict(r) for r in store.db.execute(f"SELECT * FROM {t} WHERE sn=? ORDER BY rowid", (sn,))
        ]
    rows["robot_sample_binding"] = [
        dict(r)
        for r in store.db.execute(
            "SELECT sample_id,robot_id,NULL AS synced_generation FROM robot_sample_binding WHERE sample_id=?",
            (sn,),
        )
    ]
    rows["dexhand_capture_hashes"] = [
        dict(r)
        for r in store.db.execute(
            "SELECT d.* FROM dexhand_capture_hashes d JOIN dexhand_checks h ON d.capture_id=h.id WHERE h.sn=? ORDER BY d.rowid",
            (sn,),
        )
    ]
    for group in rows.values():
        for row in group:
            row.pop("sequence", None)
            row.pop("seq", None)
    return rows


def file_info(path, kind, ref, name, item, blocks):
    if path.is_symlink() or not path.is_file():
        raise ValueError("原件缺失")
    h = hashlib.sha256()
    parts = []
    size = 0
    with path.open("rb") as stream:
        while data := stream.read(BLOCK):
            key = digest(data)
            blocks.setdefault(key, (path, size))
            parts.append(key)
            h.update(data)
            size += len(data)
    return dict(
        kind=kind, ref=ref, name=name, item=item, size=size, sha256=h.hexdigest(), parts=parts
    )


def checked_id(uid):
    if str(UUID(uid)) != uid:
        raise ValueError("原件编号错误")
    return uid


def partial(store, sn, tmp, files, missing, blocks):
    sync = MotionSync(store)
    for key, info in sync.pending().items():
        if info["sn"] != sn:
            continue
        path = tmp / checked_id(key)
        with sync.database() as db, path.open("xb") as out:
            out.write(encode(info) + b"\n")
            for channel, seq, stamp, elapsed, data in db.execute(
                "SELECT channel,seq,observed_at,elapsed,payload FROM points WHERE id=? ORDER BY channel,seq",
                (key,),
            ):
                out.write(
                    encode([channel, seq, stamp, elapsed, base64.b64encode(data).decode()]) + b"\n"
                )
        files.append(file_info(path, "partial", key, "未封存采样.jsonl", 0, blocks))
        missing.append(f"{key} 运动记录未封存，已保存可读缓存，结束并取回后再同步")


def prepare(store, sn, cid, tmp):
    identity = store.report_identity(sn) or {}
    for info in MotionSync(store).pending().values():
        if info["sn"] == sn:
            ident = {k: info[k] for k in ("robot_id", "source_kind")}
            if identity and identity != ident:
                raise ValueError("实时采集身份与本机记录不一致")
            identity = ident
    model = ledger.model_of(store, sn)
    if not model:
        raise ValueError("请先确认样品机型")
    files, missing, blocks = [], [], {}
    fields = (
        "row_key",
        "test_name",
        "verdict",
        "actual_result",
        "operator",
        "started_at",
        "ended_at",
        "notes",
        "record_id",
        "station_id",
    )
    try:
        projection = [
            {k: row.get(k) for k in fields}
            for row in store.report_rows(sn)
            if row.get("actual_result") != "未取得本项证据（未知）。"
            or row.get("operator")
            or row.get("notes")
        ]
    except (OSError, ValueError):
        projection = []
        missing.append(incident("实测明细生成失败，已保留可读的原始记录"))
    tables = items(store, sn)
    current = {r["record_id"] for r in projection}
    for history in tables["report_source_history"]:
        raw = json.loads(history["snapshot"])
        if raw.get("record_id") in current or raw.get("verdict") in (None, "未测试", "不适用"):
            continue
        projection.append({k: raw.get(k) for k in fields})
    for t, kind, id_name, data_name in (
        ("segments", "segment", "segment_id", "manifest"),
        ("attachments", "attachment", "attachment_id", "payload"),
    ):
        for row in tables[t]:
            uid = checked_id(row[id_name])
            data = json.loads(row[data_name])
            try:
                path = (
                    store.packages / uid / "segment.sqlite"
                    if t == "segments"
                    else store.attachments / uid
                )
                if path.parent.is_symlink() or data["sn"] != sn or data[id_name] != uid:
                    raise ValueError("原件身份不符")
                raw = file_info(
                    path, kind, uid, data.get("name", "segment.sqlite"), row["item"], blocks
                )
                if raw["sha256"] != data["sha256"] or raw["size"] != data["bytes"]:
                    raise ValueError("原件校验失败")
                files.append(raw)
            except (ValueError, OSError):
                missing.append(
                    incident(f"{'原始日志' if t == 'segments' else '附件'} {uid} 缺失或校验失败")
                )
                continue
            if t == "segments":
                try:
                    chart = tmp / (uid + ".json")
                    report = motion_report(store, data)
                    with _open_evidence(path) as db:
                        report["events"] = [
                            dict(at=at, detail=json.loads(payload))
                            for at, payload in db.execute(
                                "SELECT observed_at,payload FROM events ORDER BY sequence"
                            )
                        ]
                    report["fault"] = data.get("fault", "")
                    chart.write_bytes(encode(report))
                    files.append(
                        file_info(chart, "chart", uid, "运动统计与趋势.json", row["item"], blocks)
                    )
                except (ValueError, OSError, KeyError, sqlite3.Error):
                    missing.append(incident(f"{uid} 统计与曲线生成失败"))
    try:
        partial(store, sn, tmp, files, missing, blocks)
    except (ValueError, OSError, sqlite3.Error):
        missing.append(incident("实时缓存未能备份，结束记录后取回原件并重试"))
    for row in tables["results"]:
        result = json.loads(row["payload"])
        for field, kind in (("attachment_ids", "attachment"), ("segment_ids", "segment")):
            for key in result.get(field) or []:
                if not any(f["kind"] == kind and f["ref"] == key for f in files):
                    missing.append(f"结果 {row['result_id']} 缺少关联原件 {key}")
    if (
        not any(
            v
            for k, v in tables.items()
            if k
            not in (
                "sn_models",
                "robot_sample_binding",
                "manual_sample_origin",
                "board_snapshots",
                "report_source_history",
            )
        )
        and not files
    ):
        missing.append("本机只有摘要或尚无可备份的实测原件，请在原测试工位同步")
    facts = tmp / "facts.json"
    facts.write_bytes(encode(dict(sn=sn, cycle_id=cid, tables=tables, rows=projection)))
    files.append(file_info(facts, "facts", "index", "实测记录.json", 0, blocks))
    return dict(
        version=1,
        cycle_id=cid,
        robot_id=identity.get("robot_id", ""),
        source_kind=identity.get("source_kind", "unknown"),
        model=model,
        files=files,
        missing=missing,
    ), blocks


def sync(store, client, sn, state, owner, observer_issues=()):
    if state.get("backup_contract") != 1:
        return {"complete": False, "missing": ["平台未开通过程备份，仅同步了台账摘要"]}
    cid = state["cycle_id"]
    _, n = ledger.core.parse_cycle(cid)
    route = base(sn, n)
    if state["problems"] or state["unsent"]:
        return {"complete": False, "missing": state["problems"] or ["仍有未上传的台账记录"]}
    if store.free_test or store.sn_domain(sn)["system"] != "MFG":
        raise ValueError("仅支持量产整机数据")
    guard_cycle(store, sn, cid)
    with tempfile.TemporaryDirectory(dir=store.directory) as d:
        manifest, blocks = prepare(store, sn, cid, Path(d))
        manifest["missing"].extend(observer_issues)
        if any("本机只有摘要" in w for w in manifest["missing"]):
            return {"complete": False, "missing": manifest["missing"]}
        sent = 0
        keys = list(dict.fromkeys(k for f in manifest["files"] for k in f["parts"]))
        for start in range(0, len(keys), 1024):
            page = keys[start : start + 1024]
            needed = client.call("POST", route + "/missing", payload=page)["missing"]
            if not set(needed).issubset(page):
                raise ValueError("分块请求不符")
            for key in needed:
                path, offset = blocks[key]
                with path.open("rb") as stream:
                    stream.seek(offset)
                    data = stream.read(BLOCK)
                if (
                    digest(data) != key
                    or client.call("POST", route + "/blocks/" + key, body=data)["sha256"] != key
                ):
                    raise ValueError("原件上传校验失败")
                sent += 1
        result = client.call("POST", route, payload=manifest)
        if result.get("fingerprint") != digest(encode(manifest)):
            raise ValueError("平台回执与本机原件清单不一致")
        store.lock_sn_domain(sn, "MFG", owner)
        pin(store, sn, cid)
        counts = Counter(x["kind"] for x in manifest["files"])
        missing = manifest["missing"]
        tables = json.loads((Path(d) / "facts.json").read_bytes())["tables"]
        if items(store, sn) != tables:
            missing.append("同步期间有本机新记录，请再次同步")
        return dict(
            complete=not missing,
            counts=dict(counts),
            missing=missing,
            uploaded=sent,
            reused=len(keys) - sent,
            fingerprint=result["fingerprint"],
            tables_digest=digest(encode(tables)),
        )


def pin(store, sn, cid):
    with store.lock, store.db:
        store.db.execute("INSERT OR IGNORE INTO ledger_meta VALUES(?,?)", ("backup:" + sn, cid))


def guard_cycle(store, sn, cid):
    with store.lock:
        prior = store.db.execute(
            "SELECT value FROM ledger_meta WHERE key=?", ("backup:" + sn,)
        ).fetchone()
        other = store.db.execute(
            "SELECT 1 FROM ledger_events WHERE sample=? AND cycle_id<>? AND created_here=1",
            (sn, cid),
        ).fetchone()
        if (prior and prior[0] != cid) or other:
            raise ValueError("本机已有其他轮次，请使用独立的记录目录，不能跨轮合并")


def fetch(client, route, f, cache):
    sha = f["sha256"]
    size = f["size"]
    if (not HEX.fullmatch(sha) or type(size) is not int or not 0 <= size <= 8 * 1024**3
            or len(f["parts"]) != (size + BLOCK - 1) // BLOCK
            or any(not HEX.fullmatch(key) for key in f["parts"])):
        raise ValueError("下载清单无效")
    target = cache / sha
    if target.is_symlink():
        raise ValueError("缓存路径异常")
    if target.is_file():
        if file_info(target, "", "", "", 0, {})["sha256"] == sha:
            return target
        raise ValueError("已下载的原件校验失败，未覆盖原文件")
    # Keep the private staging file across cancellations. Only a complete, verified
    # object is ever linked into the evidence cache under its content hash.
    partial = cache / (sha + ".partial")
    fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as out:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("下载临时文件异常")
        h = hashlib.sha256()
        for i, key in enumerate(f["parts"]):
            offset = i * BLOCK
            length = min(BLOCK, size - offset)
            out.seek(offset)
            buf = out.read(length)
            if len(buf) != length or digest(buf) != key:
                data = client.call("GET", route + f"/files/{sha}/{i}")
                buf = base64.b64decode(data["data"], validate=True)
                if len(buf) != length or digest(buf) != key:
                    raise ValueError("下载分块校验失败")
                out.seek(offset)
                out.write(buf)
            h.update(buf)
        if h.hexdigest() != sha or out.tell() != size:
            raise ValueError("下载原件校验失败")
        out.truncate(size)
        out.flush()
        os.fsync(out.fileno())
        os.link(partial, target, follow_symlinks=False)
        os.fchmod(fd, 0o400)
        partial.unlink()
    return target


def combine(groups):
    merged = {t: [] for t in TABLES + ["robot_sample_binding", "dexhand_capture_hashes"]}
    for t in merged:
        seen = set()
        versions = reversed(groups) if t in ("report_edits", "robot_result_cache") else groups
        for tables in versions:
            counts = Counter()
            for row in tables[t]:
                raw = digest(encode(row))
                counts[raw] += 1
                token = raw, counts[raw]
                if t == "report_source_history":
                    # Materialising the same input at two stations creates distinct local
                    # timestamps for one unique (sn, row_key, source_token).
                    token = (row["row_key"], row["source_token"])
                if token not in seen:
                    seen.add(token)
                    merged[t].append(row)
        if t in (
            "light_observations",
            "calibration_confirmations",
            "estop_pairing_checks",
            "functional_checks",
            "report_source_history",
        ):
            merged[t].sort(key=lambda r: r["observed_at"])
        if t == "results":
            merged[t].sort(key=lambda r: r["created_at"])
        if t == "report_edit_history":
            merged[t].sort(key=lambda r: r["changed_at"])
    return merged


def publish_file(path, target):
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("证据路径不能使用软链接")
    if target.exists():
        if file_info(target, "", "", "", 0, {})["sha256"] != path.name:
            raise ValueError("本机已存在不同的同名原件，未覆盖")
    else:
        os.link(path, target)


def _saved_results(store, sn):
    from .factory_result_summary import report_rows

    return {r["row_key"]: (r["source_token"], r["verdict"], r["edited"], r.get("_tested_at"))
            for r in report_rows(store, sn, include_robot_inputs=True)
            if r["edited"] or r["verdict"] not in {"未测试", "不适用"}}


def _later_result(before, after, key):
    previous, current = before.get(key), after.get(key)
    return bool(previous and current and previous[-1] and current[-1] and current[-1] > previous[-1])


def _merge_robot_summary(store, sn, row, previous):
    from .robot_result_sync import _remember, _validate

    entry = json.loads(row["payload"])
    key = row["row_key"]
    robot = entry["row"]["robot_id"]
    if (entry["row_key"] != key or entry["record_id"] != row["record_id"]
            or (previous and json.loads(previous["payload"])["row"]["robot_id"] != robot)):
        raise ValueError("机器人摘要归属或记录编号不一致")
    verified = _validate({"sn": sn, "robot_id": robot, "entries": [entry]}, robot, sn)
    _remember(store, sn, verified)


def merge(store, sn, groups, files):
    from .factory_models import FactorySegmentManifest
    from .factory_store import _validate_database

    rows = combine(groups)
    warnings = []
    for t, ident, col in (
        ("segments", "segment_id", "manifest"),
        ("attachments", "attachment_id", "payload"),
    ):
        for row in rows[t][:]:
            uid = checked_id(row[ident])
            raw = json.loads(row[col])
            if raw["sn"] != sn or raw[ident] != uid:
                raise ValueError("原件标识不匹配")
            path = files.get(raw["sha256"])
            if not path:
                warnings.append(f"{uid} 缺原件，未恢复该文件")
                rows[t].remove(row)
                continue
            if path.stat().st_size != raw["bytes"]:
                raise ValueError("原件长度不符")
            if t == "segments":
                parsed = FactorySegmentManifest.model_validate(raw).model_dump(mode="json")
                if (
                    parsed["state"] == "recording"
                    or not parsed["ended_at"]
                    or parsed["segment_id"] != uid
                ):
                    raise ValueError("片段未封存")
                _validate_database(path, parsed)
                folder = store.packages / uid
                folder.mkdir(exist_ok=True, mode=0o700)
                publish_file(path, folder / "segment.sqlite")
                meta = folder / "manifest.json"
                if meta.is_symlink():
                    raise ValueError("清单路径异常")
                if not meta.exists():
                    with tempfile.NamedTemporaryFile(dir=folder) as fp:
                        fp.write(encode(raw))
                        fp.flush()
                        os.fsync(fp.fileno())
                        os.link(fp.name, meta)
                if json.loads(meta.read_bytes()) != raw:
                    raise ValueError("本机原始清单冲突")
            else:
                publish_file(path, store.attachments / uid)
    with store.lock:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            # Retain originals. A restore may change the effective verdict only
            # when the verified test time advances, never by insertion order.
            before = _saved_results(store, sn)
            local = read_rows(store, sn)
            for t, group in rows.items():
                columns = [
                    r[1]
                    for r in store.db.execute(f"PRAGMA table_info({t})")
                    if r[1] not in ("sequence", "seq")
                ]
                current = Counter(encode(r) for r in local[t])
                ids = {r[KEYS[t]]: r for r in local[t]} if t in KEYS else {}
                for row in group:
                    if set(row) != set(columns) or (
                        t != "dexhand_capture_hashes" and row.get("sn", row.get("sample_id")) != sn
                    ):
                        raise ValueError("实测记录字段或 SN 不符")
                    if t == "report_source_history" and any(
                        row["row_key"] == x["row_key"] and row["source_token"] == x["source_token"]
                        for x in local[t]
                    ):
                        continue
                    if t == "dexhand_capture_hashes" and not any(
                        x["id"] == row["capture_id"]
                        and digest(x["capture"].encode()) == row["sha256"]
                        for x in rows["dexhand_checks"]
                    ):
                        raise ValueError("灵巧手证据不匹配")
                    raw = encode(row)
                    if current[raw]:
                        current[raw] -= 1
                        continue
                    if t in KEYS:
                        key = row[KEYS[t]]
                        if t == "robot_result_cache":
                            _merge_robot_summary(store, sn, row, ids.get(key))
                            ids[key] = row
                            continue
                        if key in ids:
                            if t == "report_edits":
                                warnings.append(f"{key} 有不同版本，已保留原值，请在台账核对")
                                continue
                            if t == "segments" and ids[key]["manifest"] == row["manifest"]:
                                continue
                            raise ValueError("本机已有同编号不同内容，未覆盖")
                        ids[key] = row
                    names = ",".join(columns)
                    args = ",".join("?" for _ in columns)
                    store.db.execute(
                        f"INSERT INTO {t}({names}) VALUES({args})", [row[k] for k in columns]
                    )
            store.report_identity(sn)
            if before:
                after = _saved_results(store, sn)
                new_board = _later_result(before, after, "SYS-001")
                changed = [key for key, value in before.items() if after.get(key) != value
                           and not _later_result(before, after, key)
                           and not (new_board and key in ledger.core.BOARD_ROWS and key not in after)]
                if changed:
                    raise ValueError("取回记录会改变本机已有结果，已保留本机数据，未合并。请核对 " + "、".join(changed))
    return warnings


def restore_pending(dest, sn, pending):
    """Restore unfinished observer data strictly as pending, never as a sealed result."""
    from .factory_models import FactorySegmentStart
    from .motion_sync import CHANNELS, _sample, _timestamp

    sealed = {s["segment_id"]: s for s in dest.list_segments(sn)}
    cache = MotionSync(dest)
    if cache.path.exists():
        with cache.database() as db:
            for uid, info in sealed.items():
                db.execute(
                    "UPDATE streams SET verified_sha256=? WHERE id=? AND verified_sha256 IS NULL",
                    (info["sha256"], uid),
                )
    active = set()
    for uid, path in pending:
        if checked_id(uid) in sealed:
            continue
        with path.open("rb") as source, MotionSync(dest).database() as db:
            info = json.loads(next(source))
            if info["sn"] != sn or info["segment_id"] != uid:
                raise ValueError("实时缓存与机器人记录不匹配")
            FactorySegmentStart.model_validate(
                {k: info[k] for k in FactorySegmentStart.model_fields}
            )
            _timestamp(info["started_at"])
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO streams(id,identity) VALUES (?,?)",
                (uid, encode(info).decode()),
            )
            old = db.execute(
                "SELECT identity,verified_sha256 FROM streams WHERE id=?", (uid,)
            ).fetchone()
            if old[1] is not None or json.loads(old[0]) != info:
                raise ValueError("本地采集缓存身份冲突，未覆盖")
            offsets = dict.fromkeys(CHANNELS, 0)
            for line in source:
                channel, seq, stamp, elapsed, value = json.loads(line)
                if channel not in offsets or seq != offsets[channel] + 1:
                    raise ValueError("实时缓存采样不连续")
                offsets[channel] = seq
                data = base64.b64decode(value, validate=True)
                if channel == "events":
                    _timestamp(stamp)
                    if elapsed is not None or not isinstance(json.loads(data), dict):
                        raise ValueError("异常事件数据无效")
                else:
                    _sample((channel, seq, stamp, elapsed, data), info)
                saved = db.execute(
                    "INSERT OR IGNORE INTO points VALUES(?,?,?,?,?,?)",
                    (uid, channel, seq, stamp, elapsed, data),
                )
                if not saved.rowcount and db.execute(
                    "SELECT observed_at,elapsed,payload FROM points WHERE id=? AND channel=? AND seq=?",
                    (uid, channel, seq),
                ).fetchone() != (stamp, elapsed, data):
                    raise ValueError("实时采样冲突，已保留原始记录")
            active.add(uid)
    return [f"{uid} 仅取回未封存的采样缓存，缺少完整原件" for uid in sorted(active)]


def _sync_restore_cycle(store, client, sn, cid, sources, owner):
    identity = store.report_identity(sn)
    if identity and sources and (identity["robot_id"], identity["source_kind"]) not in sources:
        raise ValueError("当前电脑上的机器人身份与备份不一致")
    guard_cycle(store, sn, cid)
    current = ledger.sync_backend(store, client, sn, owner=owner, upload=False)
    if current["cycle_id"] != cid or current["cycle_state"] == "CLOSED":
        raise ValueError("平台轮次已变化，请重新选择")


def restore(store, client, sn, n, owner):
    from .factory_store import FactoryStore

    ledger.ensure(store)
    if not ledger.core.SN.fullmatch(sn) or not 1 <= n <= 9999:
        raise ValueError("所选 SN 或轮次无效")
    cid = ledger.core.cycle_id_for(sn, n)
    route = base(sn, n)
    if store.free_test or store.sn_domain(sn)["system"] != "MFG":
        raise ValueError("仅支持量产记录")
    inventory = client.call("GET", route)["items"]
    if not inventory:
        raise ValueError("该轮只有摘要，没有原件备份，请在原工位同步")
    remote = client.call("GET", ledger.BASE + quote(sn, safe="") + f"?cycle={n}&summaries=false")
    if remote["sn"] != sn or remote["cycle"]["cycle_id"] != cid:
        raise ValueError("平台返回了不同的机器人或轮次")
    site = getattr(client, "base_url", "")
    with store.lock:
        bound = store.db.execute(
            "SELECT value FROM ledger_meta WHERE key=?", ("site:" + sn,)
        ).fetchone()
    if bound and bound[0] != site:
        raise ValueError("当前样品已绑定其他平台")
    archive = store.directory / "ledger-evidence" / digest(encode([site, cid]))
    if archive.resolve() != archive:
        raise ValueError("恢复路径异常")
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    files, groups, notes, pending = {}, [], [], set()
    sources = set()
    for snapshot in inventory:
        m = snapshot["manifest"]
        if m["cycle_id"] != cid or digest(encode(m)) != snapshot["fingerprint"]:
            raise ValueError("清单校验失败")
        if m["robot_id"]:
            sources.add((m["robot_id"], m["source_kind"]))
        if len(sources) > 1 or (remote.get("model") and remote["model"] != m["model"]):
            raise ValueError("平台记录存在来源或机型冲突，未合并")
    closed = remote["cycle"]["state"] == "CLOSED"
    if not closed:
        # A cancelled multi-file download must not lose the platform's event inventory.
        _sync_restore_cycle(store, client, sn, cid, sources, owner)
    for snapshot in inventory:
        m = snapshot["manifest"]
        for f in m["files"]:
            path = files.get(f["sha256"]) or fetch(client, route, f, archive)
            if f["kind"] == "partial":
                pending.add((f["ref"], path))
            files[f["sha256"]] = path
            if f["kind"] == "facts":
                doc = json.loads(path.read_bytes())
                if doc["sn"] != sn or doc["cycle_id"] != cid:
                    raise ValueError("记录不属于所选样品")
                groups.append(doc["tables"])
        receipt = archive / (snapshot["fingerprint"] + ".json")
        if not receipt.exists():
            with receipt.open("xb") as fp:
                fp.write(encode(m))
    if not groups:
        raise ValueError("未找到实测索引")
    dest = FactoryStore(archive / "history") if closed else store
    try:
        ledger.ensure(dest)
        if not closed:
            _sync_restore_cycle(dest, client, sn, cid, sources, owner)
        notes.extend(merge(dest, sn, groups, files))
        notes.extend(restore_pending(dest, sn, pending))
        pin(dest, sn, cid)
        dest.lock_sn_domain(sn, "MFG", owner)
        if closed:
            if any(e["sn"] != sn or e["cycle_id"] != cid for e in remote["events"]):
                raise ValueError("取回的摘要不属于当前轮次")
            ledger.remember_cycle(dest, sn, cid, "CLOSED")
            ledger.save_events(dest, ledger.core.merge(remote["events"]).values(), on_backend=True)
        ledger.restore_summaries(dest, client, sn, cid)
        state = ledger.status(dest, sn)
        if closed:
            state["history_path"] = str(dest.directory)
            report = dest.export_test_report(sn, archive / "report")
            state["history_report"] = str(report)
        state["recovered"] = len(files)
        state["recovery_notes"] = notes
        return state
    finally:
        if closed:
            dest.close()


def collect_robot(store, sn, target, *, factory=None):
    """Read the selected robot only. A backup never starts, stops or seals a recording."""
    from .factory_client import FactoryClient

    url, robot, kind = target
    client = (factory or FactoryClient)(url)
    listing = client.list_segments()
    if (client.robot_id, client.source_kind) != (robot, kind):
        raise ValueError("采集端身份已变化，无法确认日志范围")
    if (store.report_identity(sn) or {"robot_id": robot, "source_kind": kind}) != {
        "robot_id": robot,
        "source_kind": kind,
    }:
        raise ValueError("机器人身份与记录不一致")
    local = {s["segment_id"] for s in store.list_segments(sn)}
    cache = MotionSync(store)
    _, state, opened = ledger.current_cycle(store, sn)
    missing = []
    if state == "CLOSED":
        return ["轮次已关闭，未从机器人读取其他记录"]
    if listing.get("fault"):
        missing.append("采集端存在异常，请核对原始记录")
    for row in listing["segments"]:
        uid = row["segment_id"]
        if row["sn"] != sn or uid in local:
            continue
        if opened and not ledger._in_cycle({"observed_at": row["started_at"]}, opened):
            continue
        if (row["robot_id"], row["source_kind"]) != (robot, kind):
            missing.append(f"{uid} 采集身份不匹配")
            continue
        try:
            if row["state"] == "recording":
                cache.watch(row)
                cache.copy_page(client, row)
            else:
                cache.finish(client, row)
        except (OSError, ValueError, sqlite3.Error):
            missing.append(incident(f"{uid} 原始日志取回失败"))
    return missing
