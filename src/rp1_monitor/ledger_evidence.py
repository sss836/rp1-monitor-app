"""Portable, immutable per-SN evidence. Never transfer a workstation DB or its settings."""

import base64
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import UUID

from . import ledger_progress as progress
from . import ledger_sync as ledger
from .factory_motion_report import motion_report
from .factory_store import _open_evidence
from .ledger_chart_cache import verified_chart
from .ledger_download import BLOCK, partial_file, prefetch, validate
from .logging_setup import new_incident
from .motion_sync import MotionSync

# Tables are local constants. Never use SQL identifiers supplied by a backup.
HEAD_TABLES = ("sn_interactive_heads", "interactive_head_records")
TABLES = """sn_models manual_sample_origin board_snapshots board_evidence board_assessments
calibration_checks light_observations calibration_confirmations wifi_tests dexhand_checks
estop_pairing_checks functional_checks soc_observations segments attachments results
report_source_history report_edit_history robot_result_cache report_edits""".split() + list(HEAD_TABLES)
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
    sn_interactive_heads="sn",
    interactive_head_records="id",
    board_snapshots="sn",
    manual_sample_origin="sn",
    dexhand_capture_hashes="capture_id",
)


class HistoryPending(ValueError):
    """A historical comparison is pending. Current evidence may be backed up as incomplete."""

    def __init__(self, message, *, differences=None):
        super().__init__(message)
        self.differences = differences or {}


def _comparison(previous, proposed):
    """Local UI only. Show bounded provenance, never transport raw records in messages."""
    def describe(result):
        if not result:
            return "无同项结果"
        token, verdict, edited, stamp = result
        when = stamp.astimezone().strftime("%Y-%m-%d %H:%M:%S %z") if stamp else "时间未确认"
        kind = "有人工修改" if edited else "无人工修改"
        return f"{verdict} · {when} · {kind} · 来源 {token[:12]}"

    changes = ["未找到对应的有效结果"] if not previous or not proposed else [
        label for label, old, new in zip(
            ("实测来源", "结论", "人工修改", "实测时间"), previous, proposed, strict=True
        ) if old != new
    ]
    return {"local": describe(previous), "incoming": describe(proposed), "changes": changes}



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


def read_rows(store, sn, *, include_empty_options=False):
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
    # The local snapshot and submission guards must have the very same shape.
    # Never invalidate an older sample just because this client knows SYS-016.
    if not include_empty_options and not any(rows[name] for name in HEAD_TABLES):
        for name in HEAD_TABLES:
            del rows[name]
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
    """Build complete portable facts for local use, including optional measurements."""
    manifest, blocks, _, _ = _prepare(store, sn, cid, tmp, include_head=True)
    return manifest, blocks


def _requires_head_checks(snapshot):
    for row in snapshot.get("interactive_head_records", []):
        payload = json.loads(row["payload"])
        if ("head_wifi" in payload or "av" in payload
                or {"av_observation", "yaw", "pitch"}.intersection(payload.get("changes", {}))):
            return True
    return False


def _prepare(store, sn, cid, tmp, *, include_head, include_checks=True):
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
    # The original v1 platform validates the exact table set, including nested
    # corrected SNs. Project only the wire copy. Keep the very same full local
    # snapshot for change detection throughout upload, review and submission.
    local = items(store, sn)
    scope = {}

    def wire_tables(snapshot, *, direct=False):
        if any(name in snapshot for name in HEAD_TABLES):
            # A v1-only server rejects new payload types. Never split a capture from its
            # confirmation, or let a partial projection turn an old success into the latest.
            supported = include_head and (include_checks or not _requires_head_checks(snapshot))
            if direct:
                scope["head_scope"] = "platform" if supported else "workstation"
            if not supported:
                return {name: rows for name, rows in snapshot.items() if name not in HEAD_TABLES}
        return snapshot

    tables = wire_tables(local, direct=True)
    history = []
    with store.lock:
        links = list(store.db.execute("SELECT source,robot_id,proof FROM sn_corrections WHERE target=? ORDER BY source", (sn,)))
    for source, robot, proof in links:
        if cid != sn + "#1":
            continue
        if identity.get("robot_id") != robot or store.sn_domain(source)["system"] != "MFG":
            raise ValueError("更正记录的机器人、轮次或量产平台不匹配")
        with store.lock:
            wireless = [json.loads(row[0]) for row in store.db.execute(
                "SELECT payload FROM robot_wifi_cache WHERE sample=? ORDER BY rowid",(sn,))]
        history.append(dict(sn=source, robot_id=robot, proof=proof, tables=wire_tables(items(store, source)),
                            events=ledger.local_events(store, source, source+"#1"), rows=[], wireless=wireless))
    current = {r["record_id"] for r in projection}
    for prior_row in tables["report_source_history"]:
        raw = json.loads(prior_row["snapshot"])
        if raw.get("record_id") in current or raw.get("verdict") in (None, "未测试", "不适用"):
            continue
        projection.append({k: raw.get(k) for k in fields})
    for t, kind, id_name, data_name in (
        ("segments", "segment", "segment_id", "manifest"),
        ("attachments", "attachment", "attachment_id", "payload"),
    ):
        originals = [(sn, row) for row in tables[t]]
        originals.extend((item["sn"], row) for item in history for row in item["tables"][t])
        for index, (original_sn, row) in enumerate(originals, 1):
            label = "运动日志及曲线" if kind == "segment" else "附件"
            progress.stage("prepare", f"核对{label} {index}/{len(originals)}")
            uid = checked_id(row[id_name])
            data = json.loads(row[data_name])
            try:
                path = (
                    store.packages / uid / "segment.sqlite"
                    if t == "segments"
                    else store.attachments / uid
                )
                if path.parent.is_symlink() or data["sn"] != original_sn or data[id_name] != uid:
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
                    report = verified_chart(store, cid, data, raw, motion_report)
                    with _open_evidence(path) as db:
                        report["events"] = [
                            dict(at=at, detail=json.loads(payload))
                            for at, payload in db.execute(
                                "SELECT observed_at,payload FROM events ORDER BY sequence"
                            )
                        ]
                    report["fault"] = data.get("fault", "")
                    report["sn"] = sn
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
                "sn_interactive_heads",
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
    from . import reimage
    doc = dict(sn=sn, cycle_id=cid, tables=tables, rows=projection)
    if history:
        for old in history:
            if tags := reimage.acquisitions(store, old["sn"], old["sn"] + "#1"):
                old["acquisitions"] = tags
        doc["sn_history"] = history
    if tags := reimage.acquisitions(store, sn, cid):
        doc["acquisitions"] = tags
    readings = [row for row in reimage.image_readings(store, sn, cid)
                if row["robot_id"] == identity.get("robot_id") and identity.get("source_kind") == "ros2"]
    if readings:
        doc["image_readings"] = readings
    facts.write_bytes(encode(doc))
    files.append(file_info(facts, "facts", "index", "实测记录.json", 0, blocks))
    return dict(
        version=1,
        cycle_id=cid,
        robot_id=identity.get("robot_id", ""),
        source_kind=identity.get("source_kind", "unknown"),
        model=model,
        files=files,
        missing=missing,
    ), blocks, local, scope


def sync(store, client, sn, state, owner, observer_issues=(), *, checked=None):
    if state.get("backup_contract") != 1:
        return {"complete": False, "missing": ["平台未开通过程备份，仅同步了台账摘要"]}
    cid = state["cycle_id"]
    _, n = ledger.core.parse_cycle(cid)
    route = base(sn, n)
    review = [*state.get("wireless_issues", []), *state.get("pending_issues", [])]
    if state.get("image_issue"):
        review.append(state["image_issue"])
    pending = set(state.get("deferred_ids", ()))
    if pending and pending != {e["event_id"] for e in ledger.local_events(
            store, sn, cid, where=" AND on_backend=0")}:
        return {"complete": False, "missing": ["同步期间台账发生变化，请再次同步"]}
    if (any(issue not in review for issue in state["problems"])
            or state["unsent"] != len(pending) or (pending and not state.get("pending_issues"))):
        return {"complete": False, "missing": state["problems"] or ["仍有未上传的台账记录"]}
    if store.free_test or store.sn_domain(sn)["system"] != "MFG":
        raise ValueError("仅支持量产整机数据")
    guard_cycle(store, sn, cid)
    with tempfile.TemporaryDirectory(dir=store.directory) as d:
        manifest, blocks, local, scope = _prepare(
            store, sn, cid, Path(d), include_head=ledger.supports_head_backup(state),
            include_checks=ledger.supports_head_checks(state),
        )
        if (scope.get("head_scope") == "platform" and local.get("sn_interactive_heads")
                and ledger.supports_head_report(state)):
            from . import interactive_head

            # Only the direct SN can select the model, never a corrected SN in sn_history.
            # The end-of-backup comparison and submission fences cover all these rows.
            with store.lock:
                snapshot = interactive_head.current(store, sn)
            if (manifest["model"] != "28轴" or snapshot["cycle_id"] != cid
                    or local["sn_interactive_heads"] != [{"sn": sn}]):
                raise ValueError("SYS-016 机型或轮次已变化，请重新同步。")
            scope["head_review"] = interactive_head.report_review(snapshot, extended=ledger.supports_head_checks(state))
        manifest["missing"].extend(review)
        manifest["missing"].extend(observer_issues)
        # Both a rejected transaction and unresolved edit warnings mean an incomplete
        # comparison. Do not pin a complete backup in the gap before the UI adds problems.
        if state.get("recovery_notes"):
            manifest["missing"].append("历史原件待核对，尚未完成本轮合并")
        # Match the API's reason length/count bounds even when all board children
        # need review. Never lose the incomplete flag or discard any original file.
        reasons = list(dict.fromkeys(manifest["missing"]))
        if len(reasons) > 2000:
            reasons = reasons[:1999] + [f"另有 {len(reasons)-1999} 项待核对，请查阅本机记录"]
        manifest["missing"] = [s[:255] + "…" if len(s)>256 else s for s in reasons]
        if any("本机只有摘要" in w for w in manifest["missing"]):
            return {"complete": False, "missing": manifest["missing"], **scope}
        progress.stage("upload", "比对平台缺失的原件分块")
        sent = 0
        keys = list(dict.fromkeys(k for f in manifest["files"] for k in f["parts"]))
        for start in range(0, len(keys), 1024):
            page = keys[start : start + 1024]
            needed = client.call("POST", route + "/missing", payload=page)["missing"]
            if not set(needed).issubset(page):
                raise ValueError("分块请求不符")
            for pos, key in enumerate(needed, 1):
                progress.stage("upload", f"补传原件 · 本批 {pos}/{len(needed)}")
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
                progress.count("uploaded_bytes", len(data))
        progress.stage("receipt", "正在核对平台备份回执")
        result = client.call("POST", route, payload=manifest)
        if result.get("fingerprint") != digest(encode(manifest)):
            raise ValueError("平台回执与本机原件清单不一致")
        store.lock_sn_domain(sn, "MFG", owner)
        pin(store, sn, cid)
        counts = Counter(x["kind"] for x in manifest["files"])
        missing = manifest["missing"]
        if items(store, sn) != local:
            missing.append("同步期间有本机新记录，请再次同步")
        elif checked is not None and not missing:
            # Include this workstation's own acknowledged manifest, never a concurrent upload.
            marker = _coverage([*checked, result["fingerprint"]], local)
            with store.lock, store.db:
                store.db.execute("INSERT OR REPLACE INTO ledger_meta VALUES(?,?)",
                                 ("restored:" + cid, marker))
        return dict(
            complete=not missing,
            counts=dict(counts),
            missing=missing,
            uploaded=sent,
            reused=len(keys) - sent,
            fingerprint=result["fingerprint"],
            tables_digest=digest(encode(local)),
            **scope,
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


def fetch(client, route, f, cache, *, batched=False):
    sha = f["sha256"]
    size = f["size"]
    validate(f, BLOCK)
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
    with partial_file(partial) as out:
        h = hashlib.sha256()
        for i, key in enumerate(f["parts"]):
            offset = i * BLOCK
            length = min(BLOCK, size - offset)
            out.seek(offset)
            buf = out.read(length)
            if len(buf) != length or digest(buf) != key:
                if batched:
                    raise ValueError("已取回的原件分块发生变化，请重新核对")
                progress.stage("download", f"正在取回原件 · 当前文件第 {i+1}/{len(f['parts'])} 块")
                data = client.call("GET", route + f"/files/{sha}/{i}")
                progress.count("download_bytes", length)
                progress.count("single_requests")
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
        os.fchmod(out.fileno(), 0o400)
        partial.unlink()
    return target


def combine(groups):
    merged = {t: [] for t in TABLES + ["robot_sample_binding", "dexhand_capture_hashes"]}
    for t in merged:
        seen = set()
        versions = reversed(groups) if t in ("report_edits", "robot_result_cache") else groups
        for tables in versions:
            counts = Counter()
            # Pre-SYS-016 evidence predates the optional variant and its measurements.
            if t in HEAD_TABLES and t not in tables:
                continue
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
    # A marker alone is a choice of variant, not an observation. An obsolete
    # marker must not turn a later ordinary 28-axis backup into a head sample.
    # Leave the original documents alone and always preserve actual measurements.
    if (merged["sn_interactive_heads"] and not merged["interactive_head_records"]
            and not groups[-1].get("sn_interactive_heads")):
        merged["sn_interactive_heads"] = []
    return merged


def publish_file(path, target):
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("证据路径不能使用软链接")
    if target.exists():
        if file_info(target, "", "", "", 0, {})["sha256"] != path.name:
            raise HistoryPending("本机已存在不同的同名原件，已保留双方原件，未覆盖")
    else:
        os.link(path, target)


def _saved_results(store, sn, candidates=None, restored=None, verified=None, swap=None, unverified=None):
    from .factory_result_summary import report_rows

    rows = report_rows(store, sn, include_robot_inputs=True)
    if unverified is not None:
        unverified.update({r["row_key"]: r["_unverified_result"] for r in rows if r.get("_unverified_result")})
    if swap is not None:
        for row in rows:
            if row["row_key"] == "SYS-008":
                swap.update(inputs=row.get("_robot_inputs"), candidate=row.get("_robot_candidate"),
                            mirror=bool(row.get("robot_summary")))
    if candidates is not None:
        candidates.update({r["row_key"]: r["_robot_candidate"] for r in rows if r.get("_robot_candidate")})
    if verified is not None:
        verified.update({r["row_key"]: r["_verified_parent_source"] for r in rows
                         if r.get("_verified_parent_source")})
    if restored is not None:
        restored.update({r["row_key"]: r["_restored_summary_token"] for r in rows
                         if r.get("_restored_summary_token")})
    return {r["row_key"]: (r["source_token"], r["verdict"], r["edited"], r.get("_tested_at"))
            for r in rows
            if r["edited"] or r["verdict"] not in {"未测试", "不适用"}}


def _same_swap(store, sn, prior, current, old, new):
    """Accept only a byte-equivalent robot result plus strictly older, unrelated SOC history."""
    from .factory_ledger import utc_time
    from .robot_result_sync import _matches_original

    entry = prior.get("candidate")
    if (not old or not new or old[2] or not old[-1] or old[1:] != new[1:]
            or not entry or prior.get("mirror") or not current.get("mirror")
            or current.get("candidate") or entry.get("row_key") != "SYS-008"):
        return False
    cached = store.db.execute("SELECT payload FROM robot_result_cache WHERE sn=? AND row_key='SYS-008'",
                              (sn,)).fetchone()
    if not cached:
        return False
    remote = json.loads(cached[0])
    if (not _matches_original(entry, remote)
            or digest(("robot:" + remote["record_id"]).encode()) != new[0]
            or utc_time(entry["observed_at"]) != old[-1]):
        return False
    return _older_soc_only(sn, entry["row"], prior["inputs"], current["inputs"], old[-1])


def _older_soc_only(sn, row, before, after, stamp):
    from .factory_ledger import utc_time

    if any(not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], dict)
           or not isinstance(pair[1], list) for pair in (before, after)):
        return False
    head, old = before
    links = head.get("soc_observation_ids")
    if (not old or not links or not isinstance(links, list) or head != after[0]
            or row.get("sample_id") != sn or not row.get("robot_id") or row.get("source_kind") != "human"
            or head.get("kind") != "battery_hot_swap" or head.get("sn") != sn
            or head.get("conclusion_source") != "human" or not head.get("check_id")
            or not stamp or utc_time(head.get("observed_at")) != stamp):
        return False
    for item in old + after[1]:
        if (not isinstance(item, dict) or item.get("sn") != sn
                or item.get("robot_id") != row["robot_id"] or item.get("source_kind") != "ros2"
                or not item.get("session_id") or not isinstance(item.get("observation_id"), str)
                or not item["observation_id"] or not utc_time(item.get("created_at"))):
            return False
    first = {r["observation_id"]: r for r in old}
    latest = {r["observation_id"]: r for r in after[1]}
    if (len(first) != len(old) or len(latest) != len(after[1]) or not first.keys() < latest.keys()
            or any(not isinstance(key, str) for key in links) or len(links) != len(set(links))
            or set(links) != first.keys() or any(latest[k] != v for k, v in first.items())):
        return False
    times = [utc_time(v["created_at"]) for v in old]
    sessions = {v["session_id"] for v in old}
    return max(times) <= stamp and all(
        utc_time(latest[k]["created_at"]) < min(times) and latest[k]["session_id"] not in sessions
        for k in latest.keys() - first.keys()
    )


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


def _historical_motor_edits(store, sn, key, versions, head, measured):
    """A newer verified robot receipt can leave multiple inapplicable forms in the archive."""
    from .factory_traceability import encoded
    from .motion_merge import snapshot
    from .robot_result_sync import _input_times, _record_id, source_clocks

    if key not in ("SYS-003", "SYS-004") or not head or head["kind"] != "measurement":
        return False
    receipt = (head["summary"] or {}).get("entry")
    latest = ledger.core.actual_time(head)
    if not latest or not receipt or not receipt.get("observed_at"):
        return False
    row = receipt["row"]
    rid = head["legacy_record_id"]
    if (row.get("source_kind") != "ros2" or not row.get("robot_id")
            or receipt.get("record_id") != rid or _record_id(receipt["observed_at"], row) != rid
            or digest(("robot:" + rid).encode()) != measured):
        return False
    attachments, _ = source_clocks(store, sn)
    for edit in versions:
        token = edit["source_token"]
        old = snapshot(store, sn, key, token)
        inputs = old.get("evidence_inputs")
        if (not isinstance(inputs, list) or len(inputs) < 2 or not isinstance(inputs[1], dict)
                or not isinstance(inputs[1].get("result"), dict)
                or inputs[1]["result"].get("robot_id") != row["robot_id"]
                or old.get("source_kind") != "ros2" or old.get("model") != f"{row.get('model_dof')}轴"):
            return False
        identity = [sn, key, row["model_dof"], "ros2", inputs, old["criterion"], old["criterion_source"]]
        stamp = max(_input_times(inputs, attachments), default=None)
        if not stamp or stamp >= latest or digest(encoded(identity).encode()) != token:
            return False
    return True


def _matching_edits(store, sn, cid, edits, warnings, groups=()):
    """An edit is scoped to its measured input. A replaced source is history, not a vote."""
    grouped = {}
    for edit in edits:
        grouped.setdefault(edit["row_key"], []).append(edit)
    if not any(len(v) > 1 for v in grouped.values()):
        return edits
    measured = {r["row_key"]: r["source_token"] for r in store.report_rows(sn)}
    events = ledger.local_events(store, sn, cid) if cid else []
    states = ledger.core.project(events, cid) if events else {}
    by_id = {e["event_id"]:e for e in events}
    selected = []
    for key, versions in grouped.items():
        if len(versions) == 1:
            selected.extend(versions)
            continue
        matching = [r for r in versions if r["source_token"] == measured.get(key)]
        if not matching:
            head = by_id.get(states.get(key, {}).get("head"))
            if _historical_motor_edits(store, sn, key, versions, head, measured.get(key)):
                # Source and edit history have already been imported. No old form is current.
                continue
            if head:
                original = ledger.core._row(head)
                matching = [r for r in versions if all(json.loads(r["fields"]).get(k) == original.get(k)
                                                         for k in ("verdict", "actual_result"))]
                if key in ledger.core.BOARD_GROUP and original.get("board_batch"):
                    tokens = {token for token, payload in store.db.execute(
                        "SELECT source_token,snapshot FROM report_source_history WHERE sn=? AND row_key=?", (sn, key))
                        if json.loads(payload).get("board_batch") == original["board_batch"]}
                    matching = [r for r in matching if r["source_token"] in tokens]
        if not matching and groups:
            from .ledger_edit_history import accounted_edits
            if accounted_edits(store, sn, key, versions, states, by_id, measured.get(key), groups):
                # The current receipt already includes its decision. Keep the full
                # edit trail without replaying a form on another measurement.
                continue
        if len(matching) == 1:
            selected.extend(matching)
        else:
            warnings.append(f"{key} 有多份人工修改，无法确认有效来源，已保留本机值，请核对")
    return selected


def merge(store, sn, groups, files, *, cid=None, documents=()):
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
                    raise HistoryPending("本机原始清单冲突，已保留双方原件")
            else:
                publish_file(path, store.attachments / uid)
    with store.lock:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            # Retain originals. A restore may change the effective verdict only
            # when the verified test time advances, never by insertion order.
            prior_entries, current_entries = {}, {}
            verified = {}
            prior_swap, current_swap = {}, {}
            before = _saved_results(store, sn, prior_entries, verified=verified, swap=prior_swap)
            local = read_rows(store, sn, include_empty_options=True)
            # Source tokens are only meaningful once measurements, cache and binding are loaded.
            for t in sorted(rows, key=lambda name: name == "report_edits"):
                group = rows[t]
                if t == "report_edits":
                    group = _matching_edits(store, sn, cid, group, warnings, groups)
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
                            if t == "segments":
                                if json.loads(ids[key]["manifest"]) == json.loads(row["manifest"]):
                                    continue
                                raise HistoryPending("同一片段 ID 的原件清单不一致，未覆盖")
                            raise ValueError("本机已有同编号不同内容，未覆盖")
                        ids[key] = row
                    names = ",".join(columns)
                    args = ",".join("?" for _ in columns)
                    store.db.execute(
                        f"INSERT INTO {t}({names}) VALUES({args})", [row[k] for k in columns]
                    )
            store.report_identity(sn)
            if rows.get("sn_interactive_heads") or rows.get("interactive_head_records"):
                from . import interactive_head
                interactive_head.validate_archive(store, sn)
            if cid:
                from . import reimage
                reimage.import_tags(store, sn, cid, documents)
                old_tokens = {r["source_token"] for r in local["report_source_history"]}
                store.db.executemany("INSERT OR IGNORE INTO ledger_restored VALUES(?,?,?)",
                                     [(sn, cid, r["source_token"]) for r in rows["report_source_history"]
                                      if r["source_token"] not in old_tokens])
            if cid or before:
                restored, unverified = {}, {}
                after = _saved_results(store, sn, current_entries, restored, swap=current_swap, unverified=unverified)
                if unverified:
                    differences = {}
                    for key, (candidate, reason) in unverified.items():
                        detail = _comparison(before.get(key), candidate)
                        detail["changes"].append(reason)
                        differences[key] = detail
                    raise HistoryPending(
                        "、".join(differences) + " 同一时刻的原件与摘要无法核对，已保留本机记录，未合并。"
                        "请选择待核对项查看差异，在原工位核对后重新同步。",
                        differences=differences,
                    )
                if cid:
                    from .motion_merge import remember_observations
                    remember_observations(store, sn, cid, current_entries, after, rows["report_source_history"])
                    store.db.executemany("INSERT OR IGNORE INTO ledger_restored VALUES(?,?,?)",
                                         [(sn, cid, value[0]) for key, value in after.items()
                                          if key not in before or _later_result(before, after, key)])
            if before:
                from .motion_merge import older_only
                expanded = {key for key, value in before.items()
                            if key in after and value[-1] and after[key][1:] == value[1:]
                            and older_only(store, sn, key, verified.get(key, value[0]),
                                           after[key][0], decision=value[2])}
                for key in expanded:
                    # A longer description of an unchanged observation is not a new event.
                    if key in current_entries and key in prior_entries and cid:
                        old = prior_entries[key]["record_id"]
                        new = current_entries[key]["record_id"]
                        if new != old:
                            prefix = "motion-history:" + cid + ":"
                            prior = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", (prefix + old,)).fetchone()
                            store.db.execute("INSERT OR REPLACE INTO ledger_meta VALUES(?,?)",
                                             (prefix + new, prior[0] if prior else old))
                new_board = _later_result(before, after, "SYS-001")
                changed = [key for key, value in before.items() if after.get(key) != value
                           and key not in expanded
                           and not (cid and key == "SYS-008" and _same_swap(
                               store, sn, prior_swap, current_swap, value, after.get(key)))
                           and not (cid and not value[2] and value[-1] and restored.get(key) == value[0]
                                    and after.get(key) and after[key][1] == value[1]
                                    and after[key][-1] == value[-1])
                           and not _later_result(before, after, key)
                           and not (new_board and key in ledger.core.BOARD_ROWS and key not in after)]
                if changed:
                    differences = {key: _comparison(before[key], after.get(key)) for key in changed}
                    raise HistoryPending(
                        "取回记录会改变本机已有结果，已保留本机数据，未合并。请核对 " + "、".join(changed)
                        + "。在台账选择标有“待核对”的项目，查看两边的结论、时间和来源。",
                        differences=differences,
                    )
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
    return current


def restore(store, client, sn, n, owner, *, inventory=None, expected=None):
    from .factory_store import FactoryStore

    ledger.ensure(store)
    if not ledger.core.SN.fullmatch(sn) or not 1 <= n <= 9999:
        raise ValueError("所选 SN 或轮次无效")
    cid = ledger.core.cycle_id_for(sn, n)
    route = base(sn, n)
    if store.free_test or store.sn_domain(sn)["system"] != "MFG":
        raise ValueError("仅支持量产记录")
    if inventory is None:
        inventory = client.call("GET", route)["items"]
    if not inventory:
        raise ValueError("该轮只有摘要，没有原件备份，请在原工位同步")
    remote = (ledger.read_inventory(client, sn) if expected else
              client.call("GET", ledger.BASE + quote(sn, safe="") + f"?cycle={n}&summaries=false"))
    if remote["sn"] != sn or remote["cycle"]["cycle_id"] != cid:
        raise ValueError("平台返回了不同的机器人或轮次")
    if expected and (remote["cycle"]["state"] not in ("OPEN", "SUBMITTED")
                     or ledger.core.identity_digest(remote.get("identity")) != expected["identity_digest"]
                     or remote["basis_digest"] != expected["basis_digest"]):
        raise ValueError("同步期间平台轮次、实测或机器人身份变化，请重新同步")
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
    documents = []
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
    batched = (remote.get("block_batch_contract") == 1 and hasattr(client, "backup_reader")
               and os.getenv("RP1_LEDGER_DISABLE_BATCH") != "1")
    wanted = {}
    for snapshot in inventory:
        for f in snapshot["manifest"]["files"]:
            if expected and f["kind"] == "chart":
                continue  # Regenerated locally from the verified segment.
            validate(f, BLOCK)
            sha = f["sha256"]
            known = wanted.setdefault(sha, f)
            if known["size"] != f["size"] or known["parts"] != f["parts"]:
                raise ValueError("同一原件的分块清单不一致")
            if expected and (existing := _original(store, f)):
                path = archive / sha
                if not path.exists():
                    os.link(existing, path)
    if batched:
        try:
            prefetch(client, route, wanted.values(), archive, BLOCK)
        except ValueError as exc:
            raise HistoryPending(incident("历史原件批量下载或校验失败，未合并")) from exc
    for snapshot in inventory:
        m = snapshot["manifest"]
        for f in m["files"]:
            if expected and f["kind"] == "chart":
                continue
            path = files.get(f["sha256"])
            if not path:
                progress.stage("verify", f"核验历史文件 {len(files)+1}/{len(wanted)}")
                try:
                    path = fetch(client, route, f, archive, batched=batched)
                except ValueError as exc:
                    raise HistoryPending(incident("历史原件下载或校验失败，未合并")) from exc
            if f["kind"] == "partial":
                pending.add((f["ref"], path))
            files[f["sha256"]] = path
            if f["kind"] == "facts":
                doc = json.loads(path.read_bytes())
                if doc["sn"] != sn or doc["cycle_id"] != cid:
                    raise ValueError("记录不属于所选样品")
                documents.append(doc)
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
            current = _sync_restore_cycle(dest, client, sn, cid, sources, owner)
            if expected:
                if any(current[k] != expected[k] for k in ("cycle_id","basis_digest","identity_digest")):
                    raise ValueError("下载期间平台实测或身份发生变化，已保留缓存，请重新同步")
        # Manual restores and closed-cycle exports need the same checked bodies
        # as automatic sync. A hash alone cannot identify a historical edit.
        if closed:
            if any(e["sn"] != sn or e["cycle_id"] != cid for e in remote["events"]):
                raise ValueError("取回的摘要不属于当前轮次")
            ledger.remember_cycle(dest, sn, cid, "CLOSED")
            ledger.save_events(dest, ledger.core.merge(remote["events"]).values(), on_backend=True)
        ledger.restore_summaries(dest, client, sn, cid)
        progress.stage("merge", "正在合并已校验的历史记录，保留本机修改")
        from .sn_correction import restore_history
        notes.extend(restore_history(dest, sn, documents, remote, files, owner,
                                     inventory=inventory, current=None if closed else current))
        notes.extend(merge(dest, sn, groups, files, cid=cid, documents=documents))
        notes.extend(restore_pending(dest, sn, pending))
        pin(dest, sn, cid)
        dest.lock_sn_domain(sn, "MFG", owner)
        state = ledger.status(dest, sn)
        if closed:
            state["history_path"] = str(dest.directory)
            report = dest.export_test_report(sn, archive / "report")
            state["history_report"] = str(report)
        if not closed and not notes:
            marker = _marker(dest, sn, inventory)
            with dest.lock, dest.db:
                dest.db.execute("INSERT OR REPLACE INTO ledger_meta VALUES(?,?)", ("restored:" + cid, marker))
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
    local = {s["segment_id"]: s for s in store.list_segments(sn)}
    cache = MotionSync(store)
    _, state, opened = ledger.current_cycle(store, sn)
    missing = []
    if state == "CLOSED":
        return ["轮次已关闭，未从机器人读取其他记录"]
    if listing.get("fault"):
        missing.append("采集端存在异常，请核对原始记录")
    for row in listing["segments"]:
        progress.stage("robot", "正在检查机器人上的新增日志")
        uid = row["segment_id"]
        if row["sn"] != sn:
            continue
        if opened and not ledger._in_cycle({"observed_at": row["started_at"]}, opened):
            continue
        if uid in local:
            if any(local[uid].get(k) != value for k, value in row.items()):
                missing.append(f"{uid} 机器人与本机的同编号片段不一致，已保留本机，请核对")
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


def _original(store, f):
    if f["kind"] not in ("attachment", "segment"):
        return None
    uid = checked_id(f["ref"])
    path = store.attachments / uid if f["kind"] == "attachment" else store.packages / uid / "segment.sqlite"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("原件路径异常")
    if not path.exists():
        return None
    info = file_info(path, "", "", "", 0, {})
    if any(info[k] != f[k] for k in ("sha256", "parts", "size")):
        raise HistoryPending(f"{uid} 本机与平台原件内容不同，已保留本机，请核对")
    return path


def inventory_check(store, client, sn, cid, identity):
    """Read-only. A cached manifest alone is not proof that a local original still exists."""
    guard_cycle(store, sn, cid)
    _, n = ledger.core.parse_cycle(cid)
    snapshots = client.call("GET", base(sn, n))["items"]
    archive = ledger.robot_archive(store, sn) or {}
    for field in ("hw_fingerprint", "robot_id"):
        if identity.get(field) and archive.get(field) and identity[field] != archive[field]:
            raise ValueError("主控或机器人身份与平台不一致，已暂停恢复")
    with store.lock:
        site = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", ("site:" + sn,)).fetchone()
        marker = store.db.execute("SELECT value FROM ledger_meta WHERE key=?", ("restored:" + cid,)).fetchone()
    if site and site[0] != getattr(client, "base_url", ""):
        raise ValueError("样品与当前平台不匹配")
    missing, seen = set(), set()
    for snap in snapshots:
        m = snap["manifest"]
        if m["cycle_id"] != cid or digest(encode(m)) != snap["fingerprint"]:
            raise ValueError("历史清单与轮次或摘要不符")
        if identity.get("robot_id") and m.get("robot_id") and m["robot_id"] != identity["robot_id"]:
            raise ValueError("历史原件机器人身份不符")
        for f in m["files"]:
            if f["kind"] in ("segment", "attachment") and (f["ref"], f["sha256"]) not in seen:
                if not _original(store, f):
                    missing.add(f["sha256"])
                seen.add((f["ref"], f["sha256"]))
    changed = bool(snapshots) and (not marker or not _covered(marker[0], _marker(store, sn, snapshots)))
    return snapshots, len(missing), changed


def _coverage(fingerprints, tables):
    # Local appends must not trigger a full re-import. A deletion, different source,
    # edited immutable row or different remote inventory always requires reconciliation.
    rows = Counter()
    for name, records in tables.items():
        for record in records:
            if name == "report_edits":
                # Current fields may be edited locally. The immutable edit history is
                # included in full and the token changes when the measured input changes.
                record = [record["row_key"], record["source_token"]]
            rows[digest(encode([name, record]))] += 1
    return encode([sorted(set(fingerprints)), rows]).decode()


def _covered(saved, current):
    if not saved.startswith("[") or os.getenv("RP1_LEDGER_DISABLE_INCREMENTAL") == "1":
        return saved == current
    try:
        prior, required = json.loads(saved)
        active, available = json.loads(current)
        return prior == active and Counter(required) <= Counter(available)
    except (ValueError, TypeError, RecursionError):
        incident("本机恢复标记无效，将重新核对平台原件")
        return False


def _marker(store, sn, snapshots):
    return _coverage([s["fingerprint"] for s in snapshots], items(store, sn))


def probe(store, client, sn):
    remote = ledger.read_inventory(client, sn)
    cycle = remote["cycle"]
    cid = ledger.core.cycle_id_for(sn, cycle["n"])
    if remote["sn"] != sn or cycle["cycle_id"] != cid:
        raise ValueError("样品或轮次不一致")
    if cycle["state"] not in ("OPEN", "SUBMITTED") or remote.get("backup_contract") != 1:
        return {}
    identity = remote.get("identity") or {}
    local = ledger.robot_archive(store, sn) or {}
    if (identity.get("hw_fingerprint") and local.get("hw_fingerprint")
            and identity["hw_fingerprint"] != local["hw_fingerprint"]):
        return dict(sn=sn, controller_check=True)
    snapshots, missing, changed = inventory_check(store, client, sn, cid, identity)
    before, after = (ledger.core.instance_tag(sn, x) for x in (identity, local))
    new_os = bool(before and after and before != after)
    return dict(sn=sn, missing=missing, changed=changed, backups=len(snapshots),
                reimaged=new_os or bool(after and (remote.get("installation_instance") or remote.get("reimage_instance")) == after))


def automatic(store, client, sn, state, owner, *, checked=None):
    cid = state["cycle_id"]
    snapshots, missing, changed = inventory_check(store, client, sn, cid, state["identity"])
    if checked is not None:
        checked.extend(s["fingerprint"] for s in snapshots)
    if not missing and not changed:
        return {}
    result = restore(store, client, sn, ledger.core.parse_cycle(cid)[1], owner,
                     inventory=snapshots, expected=state)
    return dict(recovered=result["recovered"], recovered_originals=missing,
                recovery_notes=result["recovery_notes"])
