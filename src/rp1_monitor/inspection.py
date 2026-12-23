"""Bounded, credential-free companion to the frozen RP002 measurement."""
import hashlib
import json
import math
import re
from datetime import datetime
from uuid import UUID

from . import wifi_archive
from .factory_board_profile import environment_of, matching_release, plugin_version
from .image_compatibility import deploy_summary
from .wifi_archive import LINKS, STATES, reply_percent
from .wifi_device import image_key


def _number(data, key):
    value = data.get(key)
    return type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value)


def _clean(value, pattern=r"[0-9A-Za-z][-0-9A-Za-z._+]{0,95}"):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else ""


def measurement(data, digest):
    """Never transfer raw inventory, addresses, SSIDs, free text errors or credentials."""
    result = dict(measurement_id=digest, code=data["code"], saved=data["saved"],
                  status=data["status"] if data.get("status") in STATES else "待复核",
                  restored=data.get("restored") is True)
    if data.get("error") and result["status"] != "已中断":
        result["status"] = "未完成"
    for key in ("dhcp_ms", "connect_ms", "start_ms"):
        if _number(data, key):
            result[key] = data[key]
    for peer in ("sta", "client", "ap"):
        for key in ("signal_pct", "freq_mhz", "channel"):
            value = data.get(peer) or {}
            if _number(value, key):
                result[key] = value[key]
    for key in LINKS:
        link = data.get(key)
        if link:
            result[key] = {k: link[k] for k in ("sent", "received", "avg_ms", "max_ms", "mbps")
                           if _number(link, k)}
    return result


def selected_rp002(db, sn, batch=None):
    """A reviewed assessment can point at an older original. Never pick by insertion time."""
    if batch:
        check = db.execute("SELECT payload,sha256 FROM board_assessments WHERE sn=? AND sha256=?",
                           (sn, batch)).fetchone()
    else:
        check = db.execute("SELECT payload,sha256 FROM board_assessments WHERE sn=? ORDER BY sequence DESC LIMIT 1",
                           (sn,)).fetchone()
    if not check:
        return None
    assessment = json.loads(check[0])
    content = {k: v for k, v in assessment.items() if k != "assessed_at"}
    raw = json.dumps(content, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if hashlib.sha256(raw.encode()).hexdigest() != check[1]:
        raise ValueError("基础自检判定记录校验失败，请核对原件")
    digest = assessment.get("inputs", {}).get("RP002")
    if not digest:
        return None
    head = db.execute("SELECT e.payload,b.robot_id FROM board_evidence e JOIN board_snapshots b ON b.sn=e.sn "
                      "WHERE e.sn=? AND e.plugin_id='RP002' AND e.sha256=? AND b.source_kind='ros2'",
                      (sn, digest)).fetchone()
    if not head:
        return None
    payload, robot = head
    if hashlib.sha256(payload.encode()).hexdigest() != digest:
        raise ValueError("RP002 原件摘要不匹配")
    report = json.loads(payload)
    if (report.get("sn", sn) != sn or report.get("robot_id") != robot or report.get("source_kind") != "ros2"
            or report.get("simulated") or report.get("id", "RP002") != "RP002"):
        return None
    return report, digest, assessment, check[1]


def wireless_summary(row, sn, robot):
    if (row["sn"] != sn or row["robot_id"] != robot or row.get("source_kind") != "ros2"
            or row.get("simulated") or image_key(row["environment"]) != row["image"]):
        raise ValueError("无线原件与当前机器人、SN 或镜像不一致")
    result = dict(measurement(row, row["measurement_id"]), sn=sn, robot_id=robot, source_kind="ros2",
                  image=row["image"], report_id=row.get("report_id"))
    result["verdict"] = wifi_archive.verdict(result)
    result["sha256"] = wifi_archive.digest(result)
    return result


def _originals(db, sn, robot):
    for raw, sha in db.execute("SELECT payload,sha256 FROM wifi_tests WHERE sn=? ORDER BY seq DESC", (sn,)):
        if hashlib.sha256(raw.encode()).hexdigest() != sha:
            raise ValueError("无线记录校验异常，请核对原始数据")
        data = json.loads(raw)
        if (data.get("robot_id") != robot or data.get("sn") != sn or data.get("source_kind") != "ros2"
                or data.get("simulated") or data.get("code") not in ("SYS-014", "SYS-015")):
            continue
        yield dict(data, measurement_id=sha)


def cycle_start(db, sn):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_cycles'").fetchone():
        return None
    cycle = db.execute("SELECT cycle_id,opened_at FROM ledger_cycles WHERE sample=?", (sn,)).fetchone()
    if not cycle or cycle[0] == f"{sn}#1":
        return None
    if not cycle[1]:
        raise ValueError("请先同步台账核对当前轮次的开始时间")
    start = datetime.fromisoformat(cycle[1].replace("Z", "+00:00"))
    if start.tzinfo is None:
        raise ValueError("台账轮次开始时间缺少时区")
    return start


def check_wireless_reference(db, row):
    """Direct reads and other workstations may not have the source RP002 in this store."""
    if not row.get("report_id"):
        return
    source = db.execute("SELECT payload,sha256 FROM board_evidence WHERE sn=? AND plugin_id='RP002' "
                        "AND report_id=?", (row["sn"], row["report_id"])).fetchone()
    if not source:
        return
    raw, digest = source
    report = json.loads(raw)
    if (hashlib.sha256(raw.encode()).hexdigest() != digest or report.get("robot_id") != row["robot_id"]
            or report.get("source_kind") != "ros2" or report.get("simulated")
            or report.get("sn", row["sn"]) != row["sn"] or report.get("report_id") != row["report_id"]
            or image_key(environment_of(report)) != row["image"]):
        raise ValueError("无线记录与原 RP002 的身份或镜像不一致，请核对原件")


def wireless_order(row):
    """Compare instants, never prefer an older pass. Resolve exact ties conservatively."""
    stamp = datetime.fromisoformat(row["saved"].replace("Z", "+00:00"))
    rank = {"不通过": 2, "通过": 0}.get(row["verdict"], 1)
    return stamp, rank, row["measurement_id"]


def wireless_records(db, sn, robot, *, image=None):
    """Preserve origin and original RP002 id, including direct reads without a report id."""
    local = [wireless_summary(row, sn, robot) for row in _originals(db, sn, robot)]
    cached = []
    for key, raw in db.execute("SELECT measurement_id,payload FROM robot_wifi_cache WHERE sample=? AND robot_id=?",
                               (sn, robot)):
        row = json.loads(raw)
        if row.get("measurement_id") != key:
            raise ValueError("机器人无线档案编号校验异常")
        cached.append(row)
    merged = wifi_archive.merge(sn, robot, local, cached)
    originals = {row["measurement_id"] for row in local}
    start = cycle_start(db, sn)
    records = []
    for key, row in merged.items():
        if image is not None and row["image"] != image:
            continue
        order = wireless_order(row)
        if start and order[0] < start:
            continue
        check_wireless_reference(db, row)
        records.append((order, dict(origin="local" if key in originals else "robot", record=row)))
    return [entry for _, entry in sorted(records, reverse=True)]


def collect(db, sn, rows, *, legacy=False):
    rp = next((r for r in rows if r.get("row_key") == "SYS-001/RP002"), None)
    if not rp or rp.get("source_kind") != "ros2":
        return None
    selected = selected_rp002(db, sn, rp.get("board_batch"))
    if not selected:
        return None
    report, digest, assessment, assessment_hash = selected
    rid = report["report_id"]
    if (rp.get("robot_id", report["robot_id"]) != report["robot_id"]
            or not (rp.get("evidence") or "").endswith(f"#board_evidence:{rid}/RP002")):
        return None
    env = environment_of(report)
    if not env:
        return None
    factory, runtime = (env.get(key) or {} for key in ("image", "runtime"))
    version = matching_release(env)
    image = None
    try:
        image = image_key(env)
    except (ValueError, TypeError, AttributeError):
        pass
    try:
        uid = str(UUID(str(factory.get("IMAGE_UUID"))))
    except ValueError:
        uid = ""
    dof = 28 if rp.get("model", "").startswith("28") else 24
    values = dict(schema="rp1.inspection.v1", sn=sn, robot_id=report["robot_id"], report_id=rid,
                  board_sha256=digest, assessment_sha256=assessment_hash, uuid=uid,
                  factory=_clean(factory.get("VERSION")), runtime=_clean(runtime.get("VERSION")),
                  revision=_clean(factory.get("REVISION")), runtime_revision=_clean(runtime.get("REVISION")),
                  board=_clean(factory.get("BOARD")), runtime_board=_clean(runtime.get("BOARD")),
                  build=_clean(factory.get("BUILD_REPOSITORY_COMMIT"), r"[a-fA-F0-9]{7,64}"),
                  profile=assessment["profile_source"], deploy=deploy_summary(env, dof),
                  applicability="适用" if image else "不适用" if version and version != "2.0.5" else "证据不足",
                  plugins={}, measurements=[])
    for key in ("RP002", "RP003", "RP012"):
        row = db.execute("SELECT payload FROM board_evidence WHERE sn=? AND plugin_id=? AND sha256=?",
                         (sn, key, assessment["inputs"].get(key))).fetchone()
        if row and (ver := _clean(plugin_version(key, json.loads(row[0])))):
            values["plugins"][key] = ver
    if image and legacy:
        # Frozen v1 CSV, trace and PDF can only describe directly bound originals.
        values["measurements"] = [measurement(row, row["measurement_id"])
                                  for row in _originals(db, sn, report["robot_id"])
                                  if row.get("report_id") == rid and row.get("image") == image
                                  and image_key(row["environment"]) == image]
    elif image:
        for entry in wireless_records(db, sn, report["robot_id"], image=image):
            values["measurements"].append(dict(entry["record"], origin=entry["origin"]))
    return values


def describe(r):
    items = [f"{name} {r[k]} ms" for k, name in (("dhcp_ms", "DHCP"), ("connect_ms", "联网"),
             ("start_ms", "启动")) if k in r]
    for k, name in LINKS.items():
        v = r.get(k)
        if v:
            rate = f" {v['mbps']} Mbit/s" if "mbps" in v else ""
            items.append(f"{name}{rate} · 回包 {v.get('received','—')}/{v.get('sent','—')} · 回包率 {reply_percent(v)} · "
                         f"平均/最大 {v.get('avg_ms','—')}/{v.get('max_ms','—')} ms")
    items.append("网络已恢复" if r.get("restored") else "恢复未确认")
    return "\n".join(items)
