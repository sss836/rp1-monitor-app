"""Bounded, credential-free companion to the frozen RP002 measurement."""
import hashlib
import json
import math
import re
from uuid import UUID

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


def collect(db, sn, rows):
    rp = next((r for r in rows if r.get("row_key") == "SYS-001/RP002"), None)
    if not rp or rp.get("source_kind") != "ros2":
        return None
    head = db.execute("SELECT payload,sha256 FROM board_evidence WHERE sn=? AND plugin_id='RP002' "
                      "ORDER BY sequence DESC LIMIT 1", (sn,)).fetchone()
    if not head:
        return None
    payload, digest = head
    if hashlib.sha256(payload.encode()).hexdigest() != digest:
        raise ValueError("RP002 原件摘要不匹配")
    report = json.loads(payload)
    rid = report["report_id"]
    if not (rp.get("evidence") or "").endswith(f"#board_evidence:{rid}/RP002"):
        return None
    env = environment_of(report)
    if not env:
        return None
    check = db.execute("SELECT payload,sha256 FROM board_assessments WHERE sn=? ORDER BY sequence DESC LIMIT 1",
                       (sn,)).fetchone()
    assessment = json.loads(check[0]) if check else {}
    if assessment.get("inputs", {}).get("RP002") != digest:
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
                  board_sha256=digest, assessment_sha256=check[1], uuid=uid,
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
    if image:
        for raw, sha in db.execute("SELECT payload,sha256 FROM wifi_tests WHERE sn=? ORDER BY seq DESC", (sn,)):
            if hashlib.sha256(raw.encode()).hexdigest() != sha:
                raise ValueError("无线记录校验异常，请核对原始数据")
            data = json.loads(raw)
            if (data.get("robot_id") == report["robot_id"] and data.get("sn") == sn
                    and data.get("report_id") == rid and data.get("image") == image
                    and data.get("source_kind") == "ros2" and data["code"] in ("SYS-014", "SYS-015")
                    and image_key(data["environment"]) == image):
                values["measurements"].append(measurement(data, sha))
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
