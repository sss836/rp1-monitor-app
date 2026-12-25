"""Require a fresh device read and an explicit same-unit check before a hardware rebind."""

from urllib.parse import quote

from . import factory_ledger as core
from . import ledger_sync as ledger


def reject(message):
    raise ledger.LedgerSyncError("ledger_identity_stale", message)


def inspect_controller(store, client, state, context, binding, confirmation=None, *, exchange=None, live=None):
    """Read before writing. An interrupted confirmation is never authorization for another device."""
    exchange = exchange or ledger.station_ledger
    sn = state["sn"]
    known = state.get("identity") or {}
    prior = ledger.robot_archive(store, sn) or {}
    local = store.report_identity(sn) or {}
    robot = context["robot_id"]
    if any(x.get("robot_id") and x["robot_id"] != robot for x in (known, prior, local)):
        reject("当前机器人编号与该 SN 的登记不一致。请核对铭牌和平台档案，未自动归并。")
    live = live or exchange(context, {"op": "read", "cycle_id": state["cycle_id"]})
    header = live.get("header") or {}
    if (
        live.get("robot_id") != robot
        or live.get("sn") != sn
        or live.get("installed_sn") not in (None, sn)
        or header.get("sn", sn) != sn
        or header.get("robot_id", robot) != robot
    ):
        reject("实机 SN 或机器人编号不匹配，请先在采集端核对铭牌并登记。")
    wanted = dict(
        robot_id=robot,
        archive_id=header.get("archive_id"),
        hw_fingerprint=live.get("hw_fingerprint"),
        os_instance_id=live.get("os_instance_id"),
    )
    changed = any(
        x.get("hw_fingerprint") and x["hw_fingerprint"] != wanted["hw_fingerprint"]
        for x in (known, header, prior)
    )
    if not changed:
        if confirmation:
            reject("确认期间主控身份已变化，请重新同步。")
        if not header:
            reject("机器人档案尚未建立，请等待连接完成并核对 SN。")
        ledger._remember_archive(store, robot, sn, live)
        if ledger.last_status(store, sn).get("robot", {}).get("state") in {
            "identity_conflict",
            "needs_identity",
        }:
            ledger.remember_status(
                store, sn, "robot", {"state": "bound", "archive_id": header["archive_id"]}
            )
        return None
    ledger.remember_status(
        store,
        sn,
        "robot",
        {"state": "identity_conflict", "message": "主控指纹发生变化，请核对铭牌后同步。"},
    )
    if not wanted["hw_fingerprint"] or not wanted["os_instance_id"]:
        reject("未读取到当前主控或系统身份，请恢复连接后重试，不允许按空指纹归并。")
    if not known.get("hw_fingerprint") or known.get("robot_id") != robot:
        reject("平台缺少可核对的原主控身份，请核对历史档案。")
    if state.get("controller_check_contract") != 1:
        reject("平台尚未支持主控变更核对，请更新量产后台。")
    if state["cycle_state"] == "CLOSED":
        reject("本轮已关闭，请核对当前轮次。")
    if any(
        core.parse_cycle(cid)[1] > core.parse_cycle(state["cycle_id"])[1]
        for cid in live.get("cycles", ())
        if cid.startswith(sn + "#")
    ):
        reject("机器人已有更新的轮次，请先核对平台记录。")
    from .ledger_evidence import guard_cycle

    guard_cycle(store, sn, state["cycle_id"])
    scope = [
        binding,
        state["cycle_id"],
        core.identity_digest(known),
        wanted,
        header,
        context.get("generation"),
        context.get("relay_url"),
    ]
    token = core.sha256_hex(core.canonical(scope))
    if not confirmation:
        return dict(
            sn=sn,
            robot=robot,
            cycle=state["cycle_id"],
            token=token,
            os_changed=known.get("os_instance_id") != wanted["os_instance_id"],
            old=(header.get("hw_fingerprint") or prior.get("hw_fingerprint"))
            if known["hw_fingerprint"] == wanted["hw_fingerprint"]
            else known["hw_fingerprint"],
            new=wanted["hw_fingerprint"],
            count=state["event_count"],
        )
    reason = confirmation.get("reason", "").strip()
    mode = confirmation.get("mode")
    if (
        confirmation.get("token") != token
        or mode not in {"fingerprint_changed", "controller_replaced"}
        or not 2 <= len(reason) <= 400
        or not reason.isprintable()
    ):
        reject("身份、账号或轮次已变化，或缺少核对依据。请重新同步。")

    def bind():
        result = exchange(
            context,
            dict(
                op="bind",
                sn=sn,
                expected_archive_id=wanted["archive_id"],
                expected_hw_fingerprint=wanted["hw_fingerprint"],
                expected_os_instance_id=wanted["os_instance_id"],
                bound_by=ledger.origin_of(store),
                cycle_id=state["cycle_id"],
            ),
        )
        bound = result.get("header") or {}
        if (
            not bound.get("archive_id")
            or bound.get("sn") != sn
            or result.get("robot_id") != robot
            or (wanted["archive_id"] and bound["archive_id"] != wanted["archive_id"])
            or any(
                result.get(k) != wanted[k] or bound.get(k) != wanted[k]
                for k in ("hw_fingerprint", "os_instance_id")
            )
        ):
            reject("机器人返回的主控信息发生变化，请重新核对。")
        wanted["archive_id"] = bound["archive_id"]
        return result

    # A wiped robot needs an empty archive id first. No measurements are sent until the
    # platform has accepted the same device. A surviving archive is never reset.
    if not header:
        live = bind()
    if known["hw_fingerprint"] != wanted["hw_fingerprint"]:
        answer = client.call(
            "POST",
            ledger.BASE + quote(sn, safe="") + "/identity",
            payload={
                **wanted,
                "expected_archive_id": known.get("archive_id"),
                "expected_identity_digest": core.identity_digest(known),
                "expected_cycle_id": state["cycle_id"],
                "controller_check": mode,
                "reason": reason,
            },
        )
        if core.identity_digest(answer) != core.identity_digest(wanted):
            reject("平台回执与当前机器不匹配，请重新核对。")
    if header:
        live = bind()
    ledger._remember_archive(store, robot, sn, live)
    ledger.remember_status(
        store, sn, "robot", {"state": "bound", "archive_id": wanted["archive_id"]}
    )
    return None
