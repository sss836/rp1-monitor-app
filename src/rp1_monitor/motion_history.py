"""Read and restore original, sealed factory logs without touching ledger decisions."""

import csv
import json
import logging
import os
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import UUID

from . import ledger_evidence as evidence
from . import ledger_progress as progress
from . import ledger_sync as ledger
from .factory_bridge import BridgeError
from .factory_client import MAX_PACKAGE_BYTES, FactoryClientError
from .factory_models import FactorySegmentManifest
from .factory_store import _open_evidence, _read_json, _sample, _verify_file
from .ledger_download import BLOCK, prefetch, validate
from .logging_setup import new_incident


class IdentityError(ValueError):
    """Keep a different machine, site, round, or data source out of this sample."""


def identity(row):
    return (row["robot_id"], row["source_kind"]) if row else None


def clean(row):
    m = FactorySegmentManifest.model_validate(
        {k: v for k, v in row.items() if k != "imported_at"}
    ).model_dump(mode="json")
    if (
        m["state"] == "recording"
        or not m["ended_at"]
        or m["bytes"] > MAX_PACKAGE_BYTES
        or set(m["sample_counts"]) != {"motion", "health"}
        or set(m["valid_counts"]) != {"motion", "health"}
        or any(not 0 <= v <= m["sample_counts"][k] for k, v in m["valid_counts"].items())
    ):
        raise ValueError("片段未封存或清单计数无效")
    return m


def local_file(store, m):
    folder = store.packages / m["segment_id"]
    if (
        folder.is_symlink()
        or folder.parent != store.packages
        or folder.resolve() != folder
        or _read_json(folder / "manifest.json") != m
    ):
        raise ValueError("本机清单与片段索引不符")
    path = folder / "segment.sqlite"
    _verify_file(path, m["bytes"], m["sha256"])
    return path


def diagnostic(source, exc):
    uid = new_incident()
    logging.getLogger("rp1.factory").exception("motion.history", extra={"incident": uid})
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    code = getattr(exc, "code", "")
    if isinstance(exc, IdentityError) or (isinstance(exc, FactoryClientError) and status == 409):
        why = "SN、机器人身份、来源或轮次不一致"
    elif status == 401 or code == "login_required":
        why = "未登录或会话已过期"
    elif status == 403 or code == "forbidden":
        why = "无权限，需量产执行员或管理员"
    elif code == "backup_missing":
        why = "原件分块缺失，平台备份不完整"
    elif status in (404, 405, 501):
        why = "接口不支持恢复"
    elif code == "cancelled":
        why = "已取消"
    elif (
        code in ("network_error", "request_deadline_exceeded")
        or status in (502, 503, 504)
        or isinstance(exc, TimeoutError)
    ):
        why = "网络异常或连接超时"
    elif isinstance(exc, (OSError, sqlite3.Error)):
        why = "本机文件或索引读写失败，请检查目录权限和可用空间"
    elif isinstance(exc, BridgeError):
        why = "请求失败" + (f"（HTTP {status}）" if status else "")
    else:
        why = "数据校验失败，请核对原件与清单"
    return f"{source}{why}（诊断编号 {uid}）"


@dataclass
class Segment:
    manifest: dict
    copies: set = field(default_factory=set)
    conflicts: set = field(default_factory=set)
    local_problem: str = ""
    local_missing: bool = False
    duration: float | None = None
    platform_file: dict | None = None

    @property
    def uid(self):
        return self.manifest["segment_id"]

    @property
    def local(self):
        return "local" in self.copies and not self.local_problem and not self.local_missing


@dataclass
class History:
    sn: str
    expected: tuple | None
    items: dict = field(default_factory=dict)
    issues: dict = field(default_factory=dict)
    restored: dict = field(default_factory=lambda: {"robot": 0, "platform": 0})
    failed: list = field(default_factory=list)
    before: int = 0
    reindexed: int = 0
    platform_count: int | None = None
    platform_scope: tuple | None = None
    platform_standing: dict | None = None
    review_issue: str = ""
    stale: set = field(default_factory=set)

    def add(self, source, m, file=None):
        if m["sn"] != self.sn or (self.expected and identity(m) != self.expected):
            raise IdentityError
        self.expected = identity(m)
        item = self.items.setdefault(m["segment_id"], Segment(m))
        if item.manifest != m:
            item.conflicts.update(item.copies | {source})
        if source == "platform":
            item.platform_file = file
        item.copies.add(source)
        return item

    def visible(self, kind):
        return sorted(
            (item for item in self.items.values() if item.manifest["test_type"] == kind),
            key=lambda item: (
                datetime.fromisoformat(item.manifest["started_at"].replace("Z", "+00:00")),
                item.uid,
            ),
            reverse=True,
        )

    def conflicts(self):
        return [item for item in self.items.values() if item.conflicts]

    def retain(self, previous):
        """Display the last known platform-only rows as unknown. Never restore from stale data."""
        if (
            not previous
            or not self.platform_scope
            or self.platform_scope != previous.platform_scope
        ):
            return
        if previous.platform_standing and (
            not self.expected or self.expected == identity(previous.platform_standing["row"])
        ):
            self.platform_standing = previous.platform_standing
        for old in previous.items.values():
            if (
                old.uid not in self.items
                and not old.conflicts
                and ("platform" in old.copies or old.uid in previous.stale)
                and (not self.expected or self.expected == identity(old.manifest))
            ):
                self.items[old.uid] = Segment(old.manifest)
                self.stale.add(old.uid)


def _reindex(store, history, cancelled):
    """Recover a sealed package left between directory publication and SQLite commit."""
    with store.lock:
        known = {r[0] for r in store.db.execute("SELECT segment_id FROM segments")}
    found = []
    for folder in store.packages.iterdir():
        if cancelled():
            raise BridgeError("cancelled")
        if folder.name in known or folder.name.startswith(".") or folder.is_symlink():
            continue
        try:
            if str(UUID(folder.name)) != folder.name or not folder.is_dir():
                continue
            raw = _read_json(folder / "manifest.json")
        except (ValueError, OSError):
            # Without a manifest the folder cannot be attributed to this sample.
            continue
        if not isinstance(raw, dict) or raw.get("sn") != history.sn:
            continue
        try:
            m = clean(raw)
            if m["segment_id"] != folder.name or (
                history.expected and identity(m) != history.expected
            ):
                raise IdentityError
            found.append(m)
        except (ValueError, KeyError, TypeError) as exc:
            history.issues["local"] = diagnostic("本机未入索引的片段", exc)
    if len({identity(m) for m in found}) > 1:
        history.issues["local"] = "本机未入索引的片段来自不同机器人或数据来源，未合并"
        return

    def check():
        if cancelled():
            raise BridgeError("cancelled")

    for m in found:
        check()
        try:
            path = local_file(store, m)
            result = store.import_segment(path.parent / "manifest.json", path, before_publish=check)
            history.reindexed += int(not result["duplicate"])
        except (ValueError, OSError, sqlite3.Error) as exc:
            history.issues["local"] = diagnostic("本机未入索引的片段", exc)


def local_index(store, sn, *, cancelled=lambda: False):
    history = History(sn, identity(store.report_identity(sn)))
    try:
        _reindex(store, history, cancelled)
    except OSError as exc:
        history.issues["local"] = diagnostic("本机片段目录", exc)
    for row in store.list_segments(sn):
        if cancelled():
            raise BridgeError("cancelled")
        if row["sn"] != sn:  # corrected serial numbers retain their own, immutable identity
            continue
        try:
            item = history.add("local", clean(row))
        except (ValueError, TypeError, KeyError) as exc:
            history.issues["local"] = diagnostic("本机片段清单", exc)
            continue
        try:
            local_file(store, item.manifest)
            item.duration = store.segment_summary(item.uid)["duration_seconds"]
        except FileNotFoundError:
            item.local_missing = True
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
            item.local_problem = diagnostic("本机", exc)
    history.before = sum(s.local for s in history.items.values())
    return history


def robot_index(history, client, target):
    listing = client.list_segments()
    if (client.robot_id, client.source_kind) != target or (
        history.expected and target != history.expected
    ):
        raise IdentityError
    history.expected = target
    for row in listing["segments"]:
        if row["sn"] != history.sn or row["state"] == "recording":
            continue
        progress.stage("robot", "核对机器人已结束片段")
        if identity(row) != target:
            raise IdentityError
        m = clean(client.manifest(row["segment_id"]))
        if any(m.get(k) != v for k, v in row.items()):
            raise ValueError("机器人清单与片段列表不一致")
        history.add("robot", m)
    if listing.get("fault"):
        raise ValueError("采集端片段状态异常")


def _scope(store, sn, client, cid, robot):
    if store.free_test or store.sn_domain(sn)["system"] != "MFG":
        raise IdentityError
    with store.lock:
        site = store.db.execute(
            "SELECT value FROM ledger_meta WHERE key=?", ("site:" + sn,)
        ).fetchone()
        local_cid, state, _ = ledger.current_cycle(store, sn)
        if (
            (site and site[0] != client.base_url)
            or local_cid != cid
            or state == "CLOSED"
            or identity(store.report_identity(sn)) not in (None, robot)
        ):
            raise IdentityError
        evidence.guard_cycle(store, sn, cid)


def _standing_head(remote, client, sn, cid, robot, model):
    """Read one effective decision, never import it into the local event or report tables."""
    from .robot_result_sync import _record_id

    line = next((r for r in remote.get("rows", ()) if r["row_key"] == "SYS-009"), None)
    if not line or line.get("status") != "有效" or line.get("original") not in ("通过", "不通过"):
        return None
    head = line["head"]
    stub = next(e for e in remote["events"] if e["event_id"] == head)
    if not stub.get("summary_sha256") or not robot or robot[1] != "ros2":
        return None
    query = urlencode(
        dict(cycle=ledger.core.parse_cycle(cid)[1], summaries="true", summary_ids=head)
    )
    reply = client.call("GET", ledger.BASE + quote(sn, safe="") + "?" + query)
    if reply.get("cycle_id") != cid:
        raise IdentityError
    (event,) = reply["events"]
    event = ledger.core.normalize(event)
    if (
        event["event_id"] != head
        or event["cycle_id"] != cid
        or event["sn"] != sn
        or event["row_key"] != "SYS-009"
        or event["kind"] not in ("measurement", "manual")
        or event["verdict"] != line["original"]
        or event["summary_sha256"] != stub["summary_sha256"]
    ):
        raise IdentityError
    entry = event["summary"]["entry"]
    row = entry["row"]
    if (
        row["sample_id"] != sn
        or row["row_key"] != "SYS-009"
        or entry["row_key"] != "SYS-009"
        or identity(row) != robot
        or row["model_dof"] != model
        or row["verdict"] != event["verdict"]
        or entry["record_id"] != event["legacy_record_id"]
        or _record_id(entry["observed_at"], row) != entry["record_id"]
    ):
        raise IdentityError
    return entry


def platform_index(history, store, client):
    """Only GET inventories and verified facts. A chart/summary is never a segment."""
    sn = history.sn
    if store.free_test or store.sn_domain(sn)["system"] != "MFG" or client.system != "MFG":
        raise IdentityError
    ledger.ensure(store)
    cid, _, _ = ledger.current_cycle(store, sn)
    _scope(store, sn, client, cid, history.expected)
    history.platform_scope = (sn, cid, client.base_url, getattr(client, "generation", None))
    remote = ledger.read_inventory(client, sn)
    if remote.get("sn") != sn:
        raise IdentityError
    if remote.get("backup_contract") != 1:
        raise BridgeError("unsupported", 405)
    cycle = remote.get("cycle") or {}
    if not cycle or cycle.get("state") == "NEW":
        return None
    if cycle["cycle_id"] != cid or cycle["state"] not in ("OPEN", "SUBMITTED"):
        raise IdentityError
    bound = ledger.robot_archive(store, sn) or {}
    ident = remote.get("identity") or {}
    if ident.get("sn", sn) != sn or (
        history.expected
        and ident.get("robot_id")
        and history.expected != (ident["robot_id"], "ros2")
    ):
        raise IdentityError
    for key in ("robot_id", "hw_fingerprint"):
        if bound.get(key) and ident.get(key) and bound[key] != ident[key]:
            raise IdentityError
    _, n = ledger.core.parse_cycle(cid)
    route = evidence.base(sn, n)
    snapshots = client.call("GET", route)["items"]
    cache = (
        store.directory
        / "motion-downloads"
        / evidence.digest(evidence.encode([client.base_url, cid]))
    )
    if cache.resolve() != cache:
        raise ValueError("缓存目录不符")
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    batched = (
        remote.get("block_batch_contract") == 1
        and hasattr(client, "backup_reader")
        and os.getenv("RP1_LEDGER_DISABLE_BATCH") != "1"
    )
    for number, snap in enumerate(snapshots, 1):
        progress.stage("inventory", f"核对平台原件清单 {number}/{len(snapshots)}")
        manifest = snap["manifest"]
        if evidence.digest(evidence.encode(manifest)) != snap["fingerprint"]:
            raise ValueError("清单校验失败")
        if manifest["cycle_id"] != cid:
            raise IdentityError
        originals = [f for f in manifest["files"] if f["kind"] == "segment"]
        if not originals:
            continue
        expected = identity(manifest)
        if (
            expected[1] != "ros2"
            or not expected[0]
            or expected[0]
            != (ident.get("robot_id") or bound.get("robot_id") or (history.expected or (None,))[0])
            or (history.expected and expected != history.expected)
            or (remote.get("model") and manifest["model"] != remote["model"])
            or manifest["model"] != ledger.model_of(store, sn)
        ):
            raise IdentityError
        (facts,) = [f for f in manifest["files"] if f["kind"] == "facts"]
        validate(facts, BLOCK)
        if batched:
            prefetch(client, route, [facts], cache)
        doc = json.loads(evidence.fetch(client, route, facts, cache, batched=batched).read_bytes())
        if (doc["sn"], doc["cycle_id"]) != (sn, cid):
            raise IdentityError
        files = {(f["ref"], f["sha256"], f["size"]): f for f in originals}
        for record in doc["tables"]["segments"]:
            m = clean(json.loads(record["manifest"]))
            if (
                record["sn"] != sn
                or record["segment_id"] != m["segment_id"]
                or identity(m) != expected
            ):
                raise IdentityError
            original = files.get((m["segment_id"], m["sha256"], m["bytes"]))
            if not original and manifest.get("missing"):
                continue
            if not original:
                raise ValueError("缺少与索引匹配的原件")
            validate(original, BLOCK)
            history.add("platform", m, original)
    try:
        robot = history.expected or ((ident["robot_id"], "ros2") if ident.get("robot_id") else None)
        if remote.get("model") == ledger.model_of(store, sn):
            history.platform_standing = _standing_head(
                remote, client, sn, cid, robot, store.model_dof(sn)
            )
    except Exception as exc:
        # A summary can be absent or temporarily unavailable independently of the raw backup.
        history.review_issue = diagnostic("平台站立结论", exc)
    return cid, route, cache, batched, ledger.core.identity_digest(ident), remote.get("model")


def _restore(store, item, source, robot, client, context, cancelled):
    m = item.manifest
    with tempfile.TemporaryDirectory(dir=store.directory, prefix=".motion-") as tmp:
        if source == "robot":
            manifest, data = robot.stage_segment(item.uid, tmp, expected_info=m)
        else:
            cid, route, cache, batched, expected_id, model = context
            original = item.platform_file
            if batched:
                prefetch(client, route, [original], cache)
            data = evidence.fetch(client, route, original, cache, batched=batched)
            manifest = Path(tmp) / "manifest.json"
            manifest.write_bytes(evidence.encode(m))
            client.check_cancel()
            latest = ledger.read_inventory(client, m["sn"])
            cycle = latest.get("cycle") or {}
            if (
                latest.get("sn") != m["sn"]
                or cycle.get("cycle_id") != cid
                or cycle.get("state") not in ("OPEN", "SUBMITTED")
                or latest.get("model") != model
                or (model and model != ledger.model_of(store, m["sn"]))
                or ledger.core.identity_digest(latest.get("identity") or {}) != expected_id
            ):
                raise IdentityError
            _scope(store, m["sn"], client, cid, identity(m))
        # Recheck after network IO. No domain lock or platform job is held during downloads.
        if cancelled():
            raise BridgeError("cancelled")
        if clean(_read_json(manifest)) != m or identity(store.report_identity(m["sn"])) not in (
            None,
            identity(m),
        ):
            raise IdentityError

        def valid():
            if cancelled():
                raise BridgeError("cancelled")
            if source == "platform":
                client.check_cancel()
                _scope(store, m["sn"], client, cid, identity(m))

        imported = store.import_segment(
            manifest,
            data,
            before_publish=valid,
            repair_missing=item.local_missing,
            platform_copy=bool(context and item.platform_file),
        )
        item.duration = store.segment_summary(item.uid)["duration_seconds"]
        item.local_missing = False
        item.copies.add("local")
        return not imported["duplicate"]


def refresh(
    store,
    sn,
    *,
    robot=None,
    target=None,
    client=None,
    get_reader=None,
    previous=None,
    robot_issue="机器人未连接",
    platform_issue="平台未登录",
    sync=False,
    selected=None,
    cancelled=lambda: False,
    show=lambda h: None,
):
    """An explicit sync restores missing files only. It never sends results or changes verdicts."""
    history = local_index(store, sn, cancelled=cancelled)
    history.issues.update(
        robot="机器人查询中" if robot else robot_issue,
        platform="平台查询中" if client or get_reader else platform_issue,
    )
    show(history)
    if robot:
        try:
            progress.stage("robot", "正在查询机器人历史片段")
            robot_index(history, robot, target)
            history.issues.pop("robot")
        except Exception as exc:
            history.issues["robot"] = diagnostic("机器人", exc)
        show(history)
    context = None
    if client or get_reader:
        try:
            progress.stage("inventory", "正在查询平台原件备份")
            if get_reader:
                client = get_reader()
            context = platform_index(history, store, client)
            history.platform_count = sum(
                "platform" in item.copies for item in history.items.values()
            )
            history.issues.pop("platform")
        except Exception as exc:
            history.issues["platform"] = diagnostic("平台", exc)
            if (
                getattr(exc, "status", None) in {500, 502, 503, 504}
                or getattr(exc, "code", "") in {"network_error", "request_deadline_exceeded"}
                or isinstance(exc, TimeoutError)
            ):
                history.retain(previous)
    if not sync:
        return history
    show(history)
    if selected:
        uid, sha, choice = selected
        item = history.items.get(uid)
        if item is None or item.manifest["sha256"] != sha or choice not in item.copies:
            history.failed.append("所选片段已变化或不可用，请核对来源")
            return history
    missing = [
        s
        for s in history.items.values()
        if (not s.local or s.conflicts) and (not selected or s.uid == selected[0])
    ]
    for i, item in enumerate(missing, 1):
        if cancelled():
            raise BridgeError("cancelled")
        if item.uid in history.stale:
            history.failed.append(f"{item.uid[:8]} · 平台状态未知，未恢复")
            continue
        if item.conflicts or item.local_problem:
            history.failed.append(
                f"{item.uid[:8]} · " + (item.local_problem or "相同 ID 内容冲突，未覆盖")
            )
            continue
        problems = []
        for source, label in (("robot", "机器人"), ("platform", "平台")):
            if (selected and source != selected[2]) or source not in item.copies:
                continue
            if source in history.issues:
                problems.append(history.issues[source])
                continue
            progress.stage("restore", f"正在从{label}取回 {i}/{len(missing)} 段", force=True)
            try:
                if _restore(store, item, source, robot, client, context, cancelled):
                    history.restored[source] += 1
                break
            except Exception as exc:
                problems.append(diagnostic(label, exc))
        else:
            history.failed.append(
                f"{item.uid[:8]} · " + ("、".join(problems) or "本机原件缺失，未找到可恢复的副本")
            )
    return history


def export_segment(store, manifest, destination):
    """Portable original plus an interoperable sample CSV. Refuse to clobber any file."""
    import io

    from .factory_store import _copy_file

    m = clean(manifest)
    path = local_file(store, m)
    target = Path(destination)
    with tempfile.TemporaryDirectory(dir=target.parent) as d:
        work = Path(d)
        original = work / "segment.sqlite"
        _copy_file(path, original, m["bytes"], m["sha256"])
        with zipfile.ZipFile(work / "record.zip", "x", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", evidence.encode(m))
            archive.write(original, "segment.sqlite")
            with (
                _open_evidence(original) as db,
                archive.open("samples.csv", "w", force_zip64=True) as raw,
                io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text,
            ):
                writer = csv.writer(text)
                writer.writerow(
                    [
                        "group",
                        "sequence",
                        "observed_at",
                        "elapsed_seconds",
                        "source_at",
                        "values",
                        "units",
                        "missing_reasons",
                    ]
                )
                for row in db.execute(
                    "SELECT group_name,sequence,observed_at,elapsed_seconds,payload FROM samples ORDER BY elapsed_seconds,group_name,sequence"
                ):
                    payload = _sample(row, m)
                    writer.writerow(
                        [
                            *row[:4],
                            json.dumps(payload.get("source_at")),
                            *(
                                json.dumps(payload.get(k, {}), ensure_ascii=False)
                                for k in ("values", "units", "missing_reasons")
                            ),
                        ]
                    )
        os.chmod(work / "record.zip", 0o600)
        os.link(work / "record.zip", target)
    return target


def standing_evidence(store, sn, row, history):
    """Link the displayed result by immutable source and ID/hash, never by SN alone."""
    from .factory_test_report import _STANDING_REVIEW
    from .motion_merge import snapshot
    from .reimage import labels

    if history.sn != sn or (
        row and (row.get("sample_id") != sn or row.get("row_key") != "SYS-009")
    ):
        return None
    platform = history.platform_standing
    if platform and (
        not row or (not row.get("edited") and row.get("verdict") in ("未测试", "待复核"))
    ):
        from .robot_result_sync import _motion_matches

        row = platform["row"]
        if identity(store.report_identity(sn)) not in (None, identity(row)):
            return None
        candidates = [
            s.manifest for s in history.visible("standing") if s.local and not s.conflicts
        ]
        attached = _motion_matches(row, [candidates], platform)
        origins = {}
        edit = None
    else:
        platform = None
        if not row:
            return None
        token = row["source_token"]
        with store.lock:
            source = snapshot(store, sn, "SYS-009", token)
            if not source or source.get("record_id") != row["record_id"]:
                return None
            inputs = source.get("evidence_inputs", [])
            attached = inputs[0] if inputs and isinstance(inputs[0], list) else []
            origins = labels(store, sn, [row])
            edit = store.db.execute(
                """SELECT * FROM report_edit_history
                WHERE sn=? AND row_key='SYS-009' AND source_token=? AND origin='local_edit'
                AND json_extract(before_json,'$.verdict')<>json_extract(after_json,'$.verdict')
                ORDER BY sequence DESC LIMIT 1""",
                (sn, token),
            ).fetchone()
    verdict = row["verdict"]
    review = _STANDING_REVIEW.findall(row.get("notes") or "")
    reviewer = reason = ""
    decision = "已保存结论" if verdict in ("通过", "不通过") else "待核对"
    if review and verdict in ("通过", "不通过"):
        _, reviewer, reason = review[-1]
        decision = "站立时长人工复核"
    elif edit and json.loads(edit["after_json"]).get("verdict") == verdict:
        decision = "人工复核"
        reviewer = edit["actor"]
        reason = edit["reason"]
    elif row.get("robot_summary"):
        decision = "机器人历史结论，判定方式未记录"
    linked = []
    for ref in attached:
        if not isinstance(ref, dict):
            continue
        item = history.items.get(ref.get("segment_id"))
        if (
            item
            and not item.conflicts
            and item.local
            and all(
                ref.get(k) == item.manifest[k]
                for k in ("sn", "robot_id", "source_kind", "test_type", "sha256")
            )
            and ref["test_type"] == "standing"
        ):
            linked.append(item)
    origin = " · ".join(
        filter(
            None,
            (
                origins.get("SYS-009"),
                ("平台上次核对" if "platform" in history.issues else "平台台账")
                if platform
                else "机器人"
                if row.get("robot_summary")
                else "本机",
                "模拟数据" if row.get("source_kind") == "simulated" else "",
            ),
        )
    )
    return dict(
        verdict=verdict,
        origin=origin,
        decision=decision,
        reviewer=reviewer,
        reason=reason,
        started=row.get("started_at"),
        ended=row.get("ended_at"),
        linked=[s for s in history.visible("standing") if s in linked],
    )
