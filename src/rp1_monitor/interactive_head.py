"""Append-only SYS-016 observations. Keep the platform's 28-axis catalog unchanged."""
import csv
import json
from pathlib import Path
from uuid import UUID, uuid4

from . import factory_ledger, head_gamepad, head_network, head_versions, ledger_sync
from .factory_store import _json, _now, _robot_id, _sn
from .factory_test_catalog import HEAD_CASE_CODE
from .head_archive import check_observation, validate_changes, validate_payload
from .head_checks import AV_NAMES, assess_av, wifi_text, wifi_verdict
from .logging_setup import scrub

BODY_CODES = tuple(f"SYS-{i:03}" for i in range(1, 14) if i != 11)
CHECKS = {
    "network": ("三板互通", "主控、NX、交互头两两互测。6 个方向各收发 4 包，丢包率为 0%。"),
    "gamepad": ("手柄穿透快检", "NX 与 RK3588 /joy 同时收到 A 键和一次同向左摇杆动作，两次松开后均复位。"),
    "quick": ("头部音视频快检", "四项自动检查均通过，退出码为 0，现场统一确认画面和声音。"),
    "yaw": ("Yaw 水平轴", "现场核对运动平顺、回中并失能。"),
    "pitch": ("Pitch 俯仰轴", "现场核对运动平顺、回中并失能。"),
}
RESULTS = {**head_network.LABELS, "av_only": "音视频通过，双轴待测", "pending": "待现场确认"}
REQUIRED = {
    "main": {"robopi-addon": "1.8.28-2", "roboparty-bms": "1.6.9-1"},
    "nx": {"roboparty-nvi": "39.2.1-4"},
    "head": {"roboparty-headapp": "0.4.47"},
}
FULL_MAPPING = ("手柄映射", "NX 和 RK3588 /joy 的适用按键、摇杆方向和扳机读数一致，松开后两端复位。")


def check_label(key, row):
    if key == "av_observation":
        return "音视频现场确认", "仅针对本次四项程序结果"
    if key == "quick" and row and "changes" in row:
        return "旧版人工快检", "仅历史留档"
    if key == "gamepad" and row and not head_gamepad.is_quick(row.get("gamepad", {})):
        return FULL_MAPPING
    return CHECKS[key]


def cycle(store, sn):
    with store.lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_cycles'").fetchone():
            return factory_ledger.cycle_id_for(sn), "NEW"
        return ledger_sync.current_cycle(store, sn)[:2]


def _parse(item):
    raw = json.loads(item["payload"])
    validate_payload(raw)
    if not factory_ledger.utc_time(item["observed_at"]) or str(UUID(item["id"])) != item["id"]:
        raise ValueError("联调记录时间或编号无效")
    _robot_id.validate_python(item["robot_id"])
    return {**dict(item), **raw}


def _history(store, sn, cid):
    rows = store.db.execute("SELECT * FROM interactive_head_records WHERE sn=? AND cycle_id=?", (sn, cid))
    records = [_parse(row) for row in rows]
    captures = {r["id"]: r for r in records if "boards" in r}
    for row in records:
        if "changes" in row:
            ref = captures.get(row["capture_id"])
            if (not ref or row["robot_id"] != ref["robot_id"]
                    or factory_ledger.utc_time(row["observed_at"]) < factory_ledger.utc_time(ref["observed_at"])):
                raise ValueError("联调结果缺少同机、同轮次的三板版本，请核对原件和工位时间")
            check_observation(row["changes"], ref)
    # Do not allow import order or the robot clock to decide which retest is current.
    return sorted(records, key=lambda r: (factory_ledger.utc_time(r["observed_at"]), r["id"]), reverse=True)


def validate_archive(store, sn):
    if not store.has_interactive_head(sn) or store.model_dof(sn) != 28:
        raise ValueError("交互头原件与本机样品机型不匹配")
    for row in store.db.execute("SELECT DISTINCT cycle_id FROM interactive_head_records WHERE sn=?", (sn,)):
        if factory_ledger.parse_cycle(row[0])[0] != sn:
            raise ValueError("交互头轮次与样品 SN 不一致")
        _history(store, sn, row[0])


def current(store, sn):
    with store.lock:
        cid, state = cycle(store, sn)
        records = _history(store, sn, cid)
        capture = next((r for r in records if "boards" in r), None)
        checks = {}
        if capture:
            # Reading unchanged versions is not a new test. A changed or partial
            # inventory starts a new group and cannot borrow historical passes.
            same = {capture["id"]}
            if all(head_versions.PACKAGES[b][0] in info["versions"] for b, info in capture["boards"].items()):
                for previous in records:
                    if "boards" in previous:
                        if previous["boards"] != capture["boards"] or previous["robot_id"] != capture["robot_id"]:
                            break
                        same.add(previous["id"])
            observations = {}
            for row in records:
                if row["id"] in same and "head_wifi" in row:
                    data = row["head_wifi"]
                    checks.setdefault("head_wifi", dict(result=wifi_verdict(data), note=wifi_text(data),
                                      at=row["observed_at"], capture_id=row["id"], head_wifi=data))
                if row["id"] in same and "av" in row:
                    outcome, _, text = assess_av(row["av"])
                    observation = observations.get(row["id"])
                    if outcome == "pass":
                        outcome = observation["changes"]["av_observation"] if observation else "pending"
                    if observation:
                        text += " · 现场" + RESULTS[outcome] + " " + observation["note"]
                    checks.setdefault("quick", dict(result=outcome, note=text.strip(), av=row["av"],
                                      at=row["observed_at"], capture_id=row["id"],
                                      observation_id=observation["id"] if observation else None))
                if row["id"] in same and "pings" in row:
                    pings = row["pings"]
                    checks.setdefault("network", dict(
                        result=head_network.verdict(pings), note=f"实测通过 {head_network.passed(pings)}/6",
                        at=row["observed_at"], capture_id=row["id"], pings=pings))
                if row["id"] in same and "gamepad" in row:
                    pad = row["gamepad"]
                    checks.setdefault("gamepad", dict(
                        result=head_gamepad.verdict(pad), note=head_gamepad.summary(pad),
                        at=row["observed_at"], capture_id=row["id"], gamepad=pad))
                if row.get("capture_id") in same:
                    for key, result in row["changes"].items():
                        note = row["note"]
                        if key == "av_observation":
                            observations.setdefault(row["capture_id"], row)
                            continue
                        if key in ("network", "gamepad") or (key == "quick" and result == "pass"):
                            # Preserve the original statements in history, separate from live evidence.
                            note = f"旧版人工登记为{RESULTS[result]}，请重新一键测试"
                            result = "incomplete"
                        checks.setdefault(key, {"result": result, "note": note, "at": row["observed_at"],
                                                "capture_id": row["capture_id"]})
        return dict(sn=sn, cycle_id=cid, closed=state == "CLOSED", capture=capture, checks=checks, history=records)


def check_binding(store, sn, robot, expected_cycle):
    if store.free_test or store.model_dof(sn) != 28 or not store.has_interactive_head(sn):
        raise ValueError("请先打开 28 轴＋交互头的样品 SN")
    if store.canonical_sn(sn) != sn:
        raise ValueError("样品 SN 已更正，请重新打开")
    _robot_id.validate_python(robot)
    identity = store.report_identity(sn)
    if identity and identity != {"robot_id": robot, "source_kind": "ros2"}:
        raise ValueError("样品与实机不匹配，请核对 SN 和机器人编号")
    cid, status = cycle(store, sn)
    if cid != expected_cycle or status == "CLOSED":
        raise ValueError("轮次已切换或关闭，请重新核对台账")


def _append(store, sn, robot, expected_cycle, data):
    sn = _sn(sn)
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        check_binding(store, sn, robot, expected_cycle)
        snapshot = current(store, sn)
        capture = snapshot["capture"]
        if "changes" in data:
            if not capture or capture["robot_id"] != robot:
                raise ValueError("当前机器人与三板版本记录不一致")
            if "av_observation" in data["changes"]:
                av = snapshot["checks"].get("quick", {})
                if av.get("capture_id") != data["capture_id"] or av.get("result") != "pending":
                    raise ValueError("这次快检已确认或已被替换，请核对最新结果")
                check_observation(data["changes"], av)
            elif data["capture_id"] != capture["id"]:
                raise ValueError("三板版本已更新，请核对后再登记结果")
        uid, at = str(uuid4()), _now()
        if snapshot["history"] and factory_ledger.utc_time(at) <= factory_ledger.utc_time(snapshot["history"][0]["observed_at"]):
            raise ValueError("本机时间未晚于已有实测记录，请检查工位时钟")
        payload = _json(validate_payload({**data, "station": store.desktop_origin}))
        store.db.execute("INSERT INTO interactive_head_records VALUES(?,?,?,?,?,?)",
                         (uid, sn, expected_cycle, robot, at, payload))
        return uid


def save_versions(store, sn, robot, expected_cycle, boards, *, pings=None):
    data = {"boards": head_versions.validate(boards)}
    if pings is not None:
        data["pings"] = head_network.validate(pings, boards)
    return _append(store, sn, robot, expected_cycle, data)


def save_gamepad(store, sn, robot, expected_cycle, boards, gamepad):
    head_versions.validate(boards)
    data = {"boards": boards, "gamepad": head_gamepad.validate(gamepad, boards)}
    return _append(store, sn, robot, expected_cycle, data)


def save_measurement(store, sn, robot, expected_cycle, boards, kind, data):
    if kind not in ("av", "head_wifi"):
        raise ValueError("未知的头板检测项目")
    return _append(store, sn, robot, expected_cycle, {"boards": boards, kind: data})


def save_results(store, sn, robot, expected_cycle, capture_id, changes, note=""):
    validate_changes(changes, note)
    if "network" in changes:
        raise ValueError("三板互通请点击「一键测试三板互通」，不支持手动填写")
    if "gamepad" in changes:
        raise ValueError("请点击「一键测试手柄穿透」，不支持手动填写")
    # Redaction can lengthen short values. Never persist a note our own history reader would reject.
    clean = scrub(note.strip())
    validate_changes(changes, clean)
    return _append(store, sn, robot, expected_cycle, dict(capture_id=capture_id, changes=changes, note=clean))


def version_text(board, row):
    if row["error"]:
        return row["error"]
    return "　".join(f"{name} {row['versions'].get(name, '未读取到已安装版本')}" for name in head_versions.PACKAGES[board])


def details(snapshot):
    for row in snapshot["history"]:
        if "boards" in row:
            for board, name in head_versions.NAMES.items():
                info = row["boards"][board]
                source = " · ".join(filter(None, [info["address"], info["model"], row["station"]]))
                yield row["observed_at"], row["id"], name, version_text(board, info), source
            if "pings" in row:
                for key in head_network.ROUTES:
                    link = row["pings"][key]
                    source = f"{link['source']} → {link['target']} · {row['station']}"
                    result = RESULTS[head_network.status(link)] + " · " + head_network.describe(link)
                    yield row["observed_at"], row["id"], head_network.direction(key), result, source
            if "head_wifi" in row:
                data = row["head_wifi"]
                yield row["observed_at"], row["id"], "交互头 Wi-Fi", RESULTS[wifi_verdict(data)], wifi_text(data)
            if "av" in row:
                status, items, text = assess_av(row["av"])
                yield row["observed_at"], row["id"], "音视频程序", RESULTS[status], text
                for name in AV_NAMES:
                    state, message = items.get(name, ("incomplete", "未收到逐项结果"))
                    yield row["observed_at"], row["id"], name, RESULTS[state], message
            if "gamepad" in row:
                pad = row["gamepad"]
                source = f"{head_gamepad.summary(pad)} · {head_gamepad.ENDINGS[pad['end']]} · {row['station']}"
                yield row["observed_at"], row["id"], check_label("gamepad", row)[0], RESULTS[head_gamepad.verdict(pad)], source
                for name, field, nx, rk, text in head_gamepad.lines(pad):
                    source = f"NX {nx} · RK3588 /joy {field} {rk} · {row['station']}"
                    yield row["observed_at"], row["id"], name, text, source
        else:
            for key, value in row["changes"].items():
                yield (row["observed_at"], row["capture_id"], check_label(key, row)[0], RESULTS[value],
                       " · ".join(filter(None, [row["note"], "人工登记", row["station"]])))


def export_csv(snapshot, directory):
    from .factory_result_summary import _csv_text

    destination = Path(directory) / f"{HEAD_CASE_CODE}-{uuid4().hex[:12]}.csv"
    with destination.open("x", newline="", encoding="utf-8-sig") as stream:
        output = csv.writer(stream)
        output.writerow(["样品 SN", "轮次", "机器人", "机型", "编号", "工位记录时间（UTC）",
                         "版本记录 ID", "项目", "实测结果", "备注或来源"])
        for row in details(snapshot):
            values = [snapshot["sn"], snapshot["cycle_id"], snapshot["capture"]["robot_id"],
                      "28轴＋交互头", "SYS-014" if row[2] == "交互头 Wi-Fi" else HEAD_CASE_CODE, *row]
            output.writerow([_csv_text(value) for value in values])
    return destination


def report_review(snapshot, *, extended=False):
    """The public subset reviewed by the operator. No notes or controller payloads."""
    checks = snapshot["checks"]
    labels = {**RESULTS, "fail": "需复测"}
    fields = CHECKS if extended else ("network", "gamepad", "quick")
    status = {key: "未测试" for key in fields}
    mode = None
    for key, row in checks.items():
        if key not in fields:
            continue
        if key == "gamepad" and "gamepad" in row:
            mode = "quick" if head_gamepad.is_quick(row["gamepad"]) else "full"
        if (key == "network" and "pings" not in row) or (key == "gamepad" and not mode):
            status[key] = "待复核"
        else:
            status[key] = labels[row["result"]]
    capture = snapshot["capture"]
    complete = capture and all(head_versions.PACKAGES[b][0] in r["versions"]
                               for b, r in capture["boards"].items())
    if extended:
        version = combine(*(r[-1] for r in comparison(snapshot)))
        status["versions"] = ("未测试" if not capture else "需复测" if version == "不通过" else version)
    values = set(status.values())
    overall = ("需复测" if "需复测" in values else "待复核" if "待复核" in values else
               "未测试" if values == {"未测试"} else "通过" if complete and values == {"通过"} else "未完成")
    if extended:
        # Return the secondary station's verdict for SYS-014 without counting it in SYS-016.
        status["head_wifi"] = labels.get(checks.get("head_wifi", {}).get("result"), "未测试")
    return dict(schema=2 if extended else 1, cycle_id=snapshot["cycle_id"], count=len(snapshot["history"]),
                mode=mode, status=overall, checks=status)


def comparison(snapshot):
    """Exact Debian versions, including revision. Other packages are recorded only."""
    capture = snapshot["capture"]
    for board, standard in REQUIRED.items():
        actual = capture["boards"][board]["versions"] if capture else {}
        for package, required in standard.items():
            found = actual.get(package)
            yield board, package, required, found, ("未读到" if not found else "通过" if found == required else "不通过")


def combine(*states):
    if "不通过" in states:
        return "不通过"
    return "通过" if states and all(s == "通过" for s in states) else "未完成"


def head_items(snapshot):
    versions = list(comparison(snapshot))
    items = {"三板版本": combine(*(v[-1] for v in versions))}
    for key in CHECKS:
        row = snapshot["checks"].get(key, {})
        name, _ = check_label(key, row)
        items[name] = RESULTS.get(row.get("result"), "未测试")
    return items


def summary(snapshot):
    if not snapshot["capture"]:
        return "未读取版本"
    items = head_items(snapshot)
    version = items.pop("三板版本")
    if version == "不通过":
        return "版本不符 · 不通过"
    if version != "通过":
        return "版本未读全 · " + ("有不通过项" if "不通过" in items.values() else "未完成")
    if "不通过" in items.values():
        return "有不通过项"
    done = sum(x == "通过" for x in items.values())
    return f"通过 {done}/{len(items)}"


def head_wifi_status(snapshot):
    return RESULTS.get(snapshot["checks"].get("head_wifi", {}).get("result"), "未测试")


def main_wireless(store, snapshot, batch=None):
    """Use the formal RP002 image and same-cycle wireless originals, including the RK cache."""
    from . import reimage
    from .factory_board_profile import environment_of
    from .inspection import selected_rp002, wireless_records
    from .wifi_device import image_key

    sn = snapshot["sn"]
    with store.lock:
        report = selected_rp002(store.db, sn, batch)
        if not report:
            identity = store.report_identity(sn)
            if not identity or identity["source_kind"] != "ros2":
                return {}
            # Wi-Fi is also available before a formal RP002. Keep it visible without
            # claiming that the image or the applicable test cycle has been verified.
            return {item["record"]["code"]: "有记录，待本轮 RP002 核验"
                    for item in wireless_records(store.db, sn, identity["robot_id"])}
        robot = report[0]["robot_id"]
        if snapshot["capture"] and snapshot["capture"]["robot_id"] != robot:
            return {}
        try:
            image = image_key(environment_of(report[0]))
        except ValueError:
            return {}
        latest, first = {}, {}
        for item in wireless_records(store.db, sn, robot, image=image):
            record = item["record"]
            code, stamp = record["code"], factory_ledger.utc_time(record["saved"])
            if code in first:
                if stamp == first[code]:
                    latest[code] = "待核对"
                continue
            first[code] = stamp
            origin = reimage.installation_source(store, sn, record["measurement_id"]) if code == "SYS-014" else ""
            latest[code] = "需补测" if origin and origin != "刷机后实测" else record["verdict"]
        return latest


def acceptance(snapshot, wireless):
    """Do not change the 28-axis ledger catalog. Apply the head policy to the final verdict."""
    items = {"主控 Wi-Fi": wireless.get("SYS-014", "未测试"),
             "交互头 Wi-Fi": head_wifi_status(snapshot),
             "主控 AP 热点": wireless.get("SYS-015", "未测试"), **head_items(snapshot)}
    failures = [f"{name} {state}" for name, state in items.items() if state != "通过"]
    return dict(status=combine(*items.values()), items=items, issues=failures)


def body_status(rows):
    from .factory_test_report import _conclusions

    projects = [r for r in rows if r["level"] == "项目"]
    verdicts = _conclusions(projects, rows)
    required = [verdicts.get(code, "未测试") for code in BODY_CODES]
    if any(row.get("source_kind") == "simulated" for row in rows):
        return "未完成"
    return combine(*required)
