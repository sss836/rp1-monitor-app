"""A reviewed same-unit correction. Old rows, signed receipts and event ids are immutable."""

import json
from urllib.parse import quote, urlencode

from . import factory_ledger as core
from . import ledger_evidence as evidence
from . import ledger_sync as ledger
from . import robot_result_sync as results
from . import wifi_archive
from .controller_review import reject
from .inspection import wireless_summary
from .local_records import domain_guard


def project_originals(events, source, target, robot, model):
    if model not in ("24轴", "28轴"):
        reject("无法核实原编号机型，请核对正式 SN、轴数和原件后重新同步。")
    dof = int(model[:2])
    pending = core.merge(events)
    mapped = {}
    while pending:
        ready = [e for e in pending.values() if all(k in mapped for k in e["parents"])]
        if not ready:
            reject("原始事件缺少父记录或存在循环，请先取回完整记录。")
        for event in ready:
            key = event["event_id"]
            if event["cycle_id"] != source + "#1" or event["sn"] != source:
                reject("原始记录包含其他轮次，已停止合并。")
            summary = dict(event["summary"] or {})
            entry = summary.get("entry")
            legacy = event["legacy_record_id"]
            if entry:
                results._validate(dict(robot_id=robot, sn=source, entries=[entry]), robot, source)
                row = entry["row"]
                if (
                    row.get("source_kind") == "simulated"
                    or row.get("model_dof") != dof
                    or row["row_key"] != event["row_key"]
                    or row["verdict"] != event["verdict"]
                ):
                    reject("原始项目、机型或结论不匹配。")
                revised = dict(row, sample_id=target)
                legacy = results._record_id(entry["observed_at"], revised)
                summary["entry"] = dict(entry, row=revised, record_id=legacy)
            elif event["row_key"] == "SYS-001/deploy-version" and event["kind"] == "measurement":
                meta = summary.get("row") or {}
                if (
                    meta.get("robot_id") != robot
                    or meta.get("model_dof") != dof
                    or (summary.get("deployment") or {}).get("robot_id") != robot
                ):
                    reject("部署版本的机器人身份不匹配。")
            elif event["kind"] != "void" or (event["summary_sha256"] and event["summary"] is None):
                reject("缺少可核对的原始摘要，已暂停合并。")
            summary["sn_source"] = dict(
                sn=source, event_id=key, summary_sha256=event["summary_sha256"]
            )
            mapped[key] = core.make_event(
                sn=target,
                cycle_id=target + "#1",
                summary=summary,
                legacy_record_id=legacy,
                parents=[mapped[p]["event_id"] for p in event["parents"]],
                **{
                    k: event[k]
                    for k in ("row_key", "kind", "verdict", "hlc", "origin", "operator", "evidence")
                },
            )
            del pending[key]
    return list(mapped.values())


def _wifi(store, source, target, robot, snap):
    def local(sn):
        return [
            {k: v for k, v in r.items() if k != "robot_summary"}
            if r.get("robot_summary")
            else wireless_summary(r, sn, robot)
            for r in store.wifi_history(sn)
        ]

    original = wifi_archive.merge(source, robot, local(source), snap["wireless"])
    copies = []
    for row in original.values():
        new = dict(row, sn=target)
        new["sha256"] = wifi_archive.digest(new)
        copies.append(new)
    return wifi_archive.merge(target, robot, local(target), snap["target_wireless"], copies)


def _validate_local(store, sn, robot, client, model):
    if store.sn_domain(sn)["system"] != "MFG":
        reject("仅可合并同一量产平台的样品。")
    ident = store.report_identity(sn)
    if ident and ident != dict(robot_id=robot, source_kind="ros2"):
        reject("本机记录的机器人编号或来源不一致。")
    with store.lock:
        site = store.db.execute(
            "SELECT value FROM ledger_meta WHERE key=?", ("site:" + sn,)
        ).fetchone()
        explicit = store.db.execute("SELECT dof FROM sn_models WHERE sn=?", (sn,)).fetchone()
    if (
        site
        and site[0] != client.base_url
        or (explicit or ident)
        and ledger.model_of(store, sn) != model
    ):
        reject("本机机型或已登记的平台不一致，请核对。")
    evidence.guard_cycle(store, sn, sn + "#1")
    cid, state, _ = ledger.current_cycle(store, sn)
    if cid != sn + "#1" or state == "CLOSED":
        reject("已关闭或不同轮次不能合并。")


def _cache(store, target, robot, events, wifi):
    indexed = core.merge(events)
    heads = core.project(indexed.values(), target + "#1", robot=robot, strict=True)
    chosen = {}
    for key, state in heads.items():
        if state["head"]:
            entry = (indexed[state["head"]]["summary"] or {}).get("entry")
            if entry:
                results._validate(dict(robot_id=robot, sn=target, entries=[entry]), robot, target)
                chosen[key] = entry
    with store.lock, store.db:
        store.db.execute(
            "INSERT OR IGNORE INTO robot_sample_binding VALUES(?,?,NULL)", (target, robot)
        )
        store._check_identity(target, robot, "ros2")
        results._remember(store, target, chosen)
        store.db.executemany(
            "INSERT OR IGNORE INTO robot_wifi_cache VALUES(?,?,?,?)",
            [
                (target, robot, key, json.dumps(row, ensure_ascii=False))
                for key, row in wifi.items()
            ],
        )


def inspect_serial(
    store,
    client,
    state,
    context,
    binding,
    confirmation=None,
    observer=None,
    *,
    exchange=None,
    live=None,
    review_scope=None,
):
    if state.get("correction_contract") != 1:
        return None
    sn, robot = state["sn"], context["robot_id"]
    exchange = exchange or ledger.station_ledger
    if state.get("identity"):
        if state["identity"]["robot_id"] != robot:
            reject("当前机器人与平台登记不符。")
        target = sn
    else:
        matches = client.call("GET", ledger.BASE + "lookup?" + urlencode({"robot_id": robot}))[
            "items"
        ]
        if not matches:
            return None
        if len(matches) != 1 or matches[0]["robot_id"] != robot:
            reject("机器人登记存在歧义，请核对平台档案。")
        target = matches[0]["sn"]
    with store.lock:
        candidates = {
            r[0]
            for r in store.db.execute(
                """SELECT sample_id FROM robot_sample_binding
            WHERE robot_id=? AND sample_id<>? AND sample_id NOT IN (SELECT source FROM sn_corrections)""",
                (robot, target),
            )
        }
    if sn != target:
        candidates.add(sn)
    live = live or exchange(context, dict(op="read", cycle_id=state["cycle_id"]))
    header = live.get("header") or {}
    candidates.update(x for x in (header.get("sn"), live.get("installed_sn")) if x and x != target)
    if not candidates and (confirmation or {}).get("mode") != "sn_correction":
        return None
    if len(candidates) != 1 or not header.get("archive_id") or live["robot_id"] != robot:
        reject("无法确定唯一原编号或当前机器人档案，请先核对身份。")
    source = candidates.pop()
    if not core.SN.fullmatch(target) or not core.SN.fullmatch(source):
        reject("样品编号格式无效。")
    with domain_guard(store, target if sn == source else source):
        primary = ledger.read_inventory(client, target)
        prior = ledger.read_inventory(client, source)
        identity = primary.get("identity") or {}
        cid = target + "#1"
        model = primary.get("model") or ledger.model_of(store, source)
        if primary["sn"] != target or prior["sn"] != source or identity.get("robot_id") != robot:
            reject("平台返回的 SN 或机器人编号不一致，请核对当前实机。")
        if prior.get("identity") or prior["cycle"]["state"] != "NEW" or prior["events"]:
            reject(f"原编号 {source} 已有独立的平台档案，需核对两份台账，未自动合并。")
        if ledger.last_receipt(store, source):
            reject(f"本机原编号 {source} 留有提交回执，请先核对平台报告。")
        if primary["cycle"]["cycle_id"] != cid or primary["cycle"]["state"] not in ("OPEN", "SUBMITTED"):
            reject(f"正式档案为 {primary['cycle']['cycle_id']}，状态 {primary['cycle']['state']}，无法合入第 1 轮。")
        if model not in {"24轴", "28轴"}:
            reject("平台和本机均缺少可核实的机型。")
        if not identity.get("archive_id"):
            reject("正式 SN 缺少平台档案编号，请核对首次登记。")
        for field,label in (("hw_fingerprint","主控指纹"),("os_instance_id","系统实例")):
            if not identity.get(field):
                reject(f"平台正式档案缺少{label}，请先核对原机登记。")
            if not live.get(field):
                reject(f"当前机器人未能读取{label}，请检查采集连接后重试。")
        hw_changed = live["hw_fingerprint"] != identity["hw_fingerprint"]
        os_changed = live["os_instance_id"] != identity["os_instance_id"]
        header_changed = any(header.get(k)!=live[k] for k in ("hw_fingerprint","os_instance_id"))
        if (hw_changed or os_changed) and primary.get("correction_identity_contract") != 1:
            reject("平台尚不支持同时核对 SN 与系统变更，请联系管理员更新后台。")
        for key in (source, target):
            _validate_local(store, key, robot, client, model)
        request = dict(
            sn=target,
            source_sn=source,
            expected_archive_id=header["archive_id"],
            expected_hw_fingerprint=live["hw_fingerprint"],
            expected_os_instance_id=live["os_instance_id"],
        )
        if header_changed:
            request["review_archive_change"] = True
        snap = exchange(context, dict(op="review_sn", **request))
        if (snap["robot_id"], snap["source_sn"], snap["sn"], snap["header"]) != (
            robot,
            source,
            target,
            header,
        ):
            reject("机器人档案已变化，请重新同步。")

        def signature():
            snapshots = [
                [
                    evidence.items(store, key),
                    sorted(e["event_id"] for e in ledger.local_events(store, key)),
                ]
                for key in (source, target)
            ]
            return core.sha256_hex(
                core.canonical(
                    [
                        binding,
                        context.get("generation"),
                        review_scope or context["relay_url"],
                        request,
                        snap["proof"],
                        core.identity_digest(identity),
                        primary["basis_digest"],
                        snapshots,
                    ]
                )
            )

        token = signature()
        if not confirmation:
            return {
                "identity_check": dict(
                    sn=sn,
                    source=source,
                    primary=target,
                    robot=robot,
                    cycle=cid,
                    token=token,
                    hw_changed=hw_changed, os_changed=os_changed, header_changed=header_changed,
                    count=primary["event_count"],
                    device=len(snap["events"]),
                    legacy=len(snap["legacy_entries"]),
                    local=len(ledger.local_events(store, source)),
                    wireless=len(snap["wireless"]),
                )
            }
        change = confirmation.get("identity_change")
        if hw_changed:
            choices = {"fingerprint_changed", "controller_replaced"}
        else:
            choices = {"os_reimaged"} if os_changed else {None}
        if change not in choices or (header_changed and confirmation.get("archive_checked") is not True):
            reject("请核对当前实机的主控、系统和原编号档案，再确认合并。")
        reason = confirmation.get("reason", "").strip()
        if (
            confirmation.get("token") != token
            or confirmation.get("mode") != "sn_correction"
            or confirmation.get("nameplate") != target
            or not 2 <= len(reason) <= 400
            or not reason.isprintable()
        ):
            reject("核对期间身份、实测或铭牌已变化，请重新同步。")
        if (
            not observer
            or tuple(observer[1:]) != (robot, "ros2")
            or observer[0].rstrip("/") != context["relay_url"].rstrip("/")
        ):
            reject("无法确认原始记录来源，请重新连接实机。")
        for key in (source, target):
            if evidence.collect_robot(store, key, observer):
                reject("机器人原件尚未取全，请结束记录后重新同步。")
        if any(r["sn"] in (source, target) for r in evidence.MotionSync(store).pending().values()):
            reject("仍有未封存的记录，请先核对日志。")
        ledger.sync_backend(store, client, target, owner=binding[0], upload=False)
        ledger.restore_summaries(store, client, target, cid)
        for key in (source, target):
            ledger.record_local(store, key)
        results._validate(
            dict(robot_id=robot, sn=source, entries=snap["legacy_entries"]), robot, source
        )
        originals = core.merge(ledger.local_events(store, source), snap["events"])
        known = {e["legacy_record_id"] for e in originals.values()}
        legacy = [
            ledger.from_v1(row, source + "#1")
            for row in snap["legacy_entries"]
            if row["record_id"] not in known
        ]
        original = list(core.merge(originals.values(), legacy).values())
        copies = project_originals(original, source, target, robot, model)
        if any(e["cycle_id"] != cid or e["sn"] != target for e in snap["target_events"]):
            reject("正式档案轮次不匹配。")
        wifi = _wifi(store, source, target, robot, snap)
        staged = signature()
        if review_scope and exchange(context, dict(op="review_sn", **request)) != snap:
            reject("核对期间机器人记录已变化，请重新连接。")
        receipt = client.call(
            "POST",
            ledger.BASE + quote(target, safe="") + "/sn-correction",
            payload=dict(
                source_sn=source,
                source_archive=header["archive_id"],
                nameplate=target,
                robot_id=robot,
                cycle_id=cid,
                model=model,
                hw_fingerprint=live["hw_fingerprint"],
                os_instance_id=live["os_instance_id"],
                identity_digest=core.identity_digest(identity),
                basis_digest=primary["basis_digest"],
                proof=token,
                reason=reason,
                **({"identity_change":change} if change else {}),
            ),
        )
        if (
            receipt["sn"],
            receipt["source_sn"],
            receipt["robot_id"],
            receipt["cycle_id"],
            receipt["source_archive"],
        ) != (target, source, robot, cid, header["archive_id"]) or signature() != staged:
            reject("回执或本机记录已变化，请重新同步。")
        if change:
            expected = core.identity_digest(dict(robot_id=robot, archive_id=header["archive_id"],
                hw_fingerprint=live["hw_fingerprint"], os_instance_id=live["os_instance_id"]))
            if receipt.get("confirmed_identity_digest") != expected:
                reject("平台未确认新的实机身份，请重新同步。")
        ledger.save_events(store, original)
        result = exchange(
            context,
            dict(op="correct_sn", bound_by=ledger.origin_of(store), proof=snap["proof"], **request),
        )
        if (
            result.get("proof") != snap["proof"]
            or result["header"]["sn"] != target
            or result["robot_id"] != robot
        ):
            reject("机器人尚未确认更正，请重新同步。")
        refreshed = ledger.sync_backend(store,client,target,owner=binding[0],upload=False)
        if any(refreshed["identity"].get(k)!=live[k] or result["header"].get(k)!=live[k]
               for k in ("hw_fingerprint","os_instance_id")):
            reject("平台和实机身份已变化，已保留原件，请重新同步。")
        ledger._remember_archive(store,robot,target,dict(live,header=result["header"]))
        ledger.save_events(store, copies, created_here=True)
        ledger.save_events(store, snap["target_events"], on_robot=True)
        _cache(store, target, robot, ledger.local_events(store, target, cid), wifi)
        synced = ledger.sync_robot(
            store, context, target, origin=ledger.origin_of(store), exchange=exchange
        )
        if synced["state"] != "synced" or synced.get("wireless_issue"):
            reject("机器人记录尚未确认完整，请重新同步。")
        ledger.remember_status(store, target, "robot", synced)
        with store.lock, store.db:
            store.db.execute(
                "INSERT OR IGNORE INTO sn_corrections VALUES(?,?,?,?)",
                (source, target, robot, token),
            )
            if store.canonical_sn(source) != target:
                raise ValueError("本机已存在其他更正方向")
        store.lock_sn_domain(source, "MFG", binding[0])
        ledger.sync_backend(store, client, target, owner=binding[0])
        return {"corrected_sn": target}


def _history_model(store, sn, remote, inventory, current):
    """A pending model can verify existing projections, never decide the cycle."""
    model = remote.get("model")
    if model in ("24轴", "28轴"):
        return model
    offer = remote.get("decision_review")
    if (
        model is not None
        or not isinstance(offer, dict)
        or offer.get("needs_model") is not True
        or offer.get("model") not in ("24轴", "28轴")
        or not current
        or not current.get("model_unresolved")
        or current.get("decision_review") != offer
    ):
        raise evidence.HistoryPending("正式机型待确认，缺少一致的候选机型。请核对样品 SN 和轴数后重新同步。")
    candidate = offer["model"]
    local = ledger.status(store, sn)
    if (
        local["cycle_id"] != remote["cycle"]["cycle_id"]
        or local["basis_digest"] != remote.get("basis_digest")
        or local["selection_digest"] != offer.get("selection_digest")
        or local["unsent"]
        or local["comparison_ids"]
    ):
        reject("本轮记录或机型判定依据已变化，请重新同步完整原件后核对。")
    if local["model"] != candidate or not inventory or any(
        s["manifest"].get("model") != candidate for s in inventory
    ):
        reject("本机、历史备份与平台候选机型不一致，请核对实物轴数和原编号。")
    return candidate


def restore_history(store, sn, documents, remote, files, owner, *, inventory, current):
    if not any(doc.get("sn_history") for doc in documents):
        return []
    model = _history_model(store, sn, remote, inventory, current)
    pending = remote.get("model") is None
    known = {e["event_id"] for e in remote["events"]} if pending else set()
    grouped = {}
    notes = []
    for doc in documents:
        for item in doc.get("sn_history", []):
            source = item["sn"]
            robot = item["robot_id"]
            if (
                source not in remote.get("corrected_sources", ())
                or source == sn
                or remote["cycle"]["cycle_id"] != sn + "#1"
                or not core.SN.fullmatch(source)
                or (remote.get("identity") or {}).get("robot_id") != robot
                or store.sn_domain(source)["system"] != "MFG"
                or store.canonical_sn(source) not in (source, sn)
                or not core.HEX64.fullmatch(item["proof"])
            ):
                reject("更正原件与平台确认记录不符。")
            if (store.report_identity(source) or {}).get("robot_id", robot) != robot:
                reject("原编号在本机属于其他机器人。")
            evidence.guard_cycle(store, source, source + "#1")
            copies = project_originals(item["events"], source, sn, robot, model)
            if pending and any(e["event_id"] not in known for e in copies):
                reject("原编号记录与本轮平台台账不一致，请核对历史原件后重新同步。")
            grouped.setdefault(source, []).append(item)
    for source, group in grouped.items():
        robot = group[0]["robot_id"]
        notes.extend(evidence.merge(store, source, [item["tables"] for item in group], files,
                                    cid=source+"#1", documents=group))
        ledger.save_events(store, [event for item in group for event in item["events"]])
        store.lock_sn_domain(source, "MFG", owner)
        with store.lock, store.db:
            store.db.execute(
                "INSERT OR IGNORE INTO sn_corrections VALUES(?,?,?,?)",
                (source, sn, robot, group[0]["proof"]),
            )
            if store.canonical_sn(source) != sn:
                reject("原编号关联的正式档案不符。")
        wifi = wifi_archive.merge(sn, robot, *(item.get("wireless", []) for item in group))
        _cache(store, sn, robot, ledger.local_events(store, sn, sn + "#1"), wifi)
    return notes
