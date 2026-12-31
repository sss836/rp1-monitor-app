"""Native pre-connection SN review. No receiver, trust changes or collector maintenance."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import ledger_sync as ledger
from .collector_manager import CollectorManager
from .controller_review import reject
from .logging_setup import registry, scrub
from .observer_update import probe
from .sn_correction import inspect_serial
from .ssh_transport import SshTunnel


def review(store, client, payload, binding):
    conflict = payload["conflict"]
    robot, target = conflict["robot_id"], binding[3]
    pair = (conflict.get("archive_sn"), conflict.get("sn"))
    pin, address = payload["host_pin"], payload["target"]
    if (not robot or robot != conflict.get("archive_robot_id") or not pin
            or conflict.get("plan") != "identity_conflict" or not conflict.get("proof")
            or not all(isinstance(x, str) and ledger.core.SN.fullmatch(x) for x in pair)
            or pair[0] == pair[1] or target not in pair):
        reject("仅可核对同一机器人编号下的两个有效 SN，请先检查连接和原登记。")
    if any(store.canonical_sn(sn) not in (sn, target) for sn in pair):
        reject("本机已有不同方向的 SN 更正记录，请核对原档案。")
    remote = ledger.read_inventory(client, target)
    if (remote.get("sn") != target or (remote.get("identity") or {}).get("robot_id") != robot
            or remote.get("correction_contract") != 1):
        reject("所选 SN 未确认是此机器人的平台正式登记，或平台不支持更正。请核对铭牌和台账。")
    state = dict(sn=target, identity=remote["identity"], cycle_id=remote["cycle"]["cycle_id"],
                 correction_contract=1)
    secret = payload["password"].get_secret_value()
    confirmation = payload.get("controller_confirmation")
    with registry.using(secret), TemporaryDirectory() as temporary:
        try:
            with closing(SshTunnel.connect(address, secret, Path(temporary) / "known_hosts",
                                          required_key=pin, confirmed_fingerprint=pin)) as tunnel:
                if probe(tunnel.transport) != conflict:
                    reject("实机或登记已变化，请从设备设置重新连接。")
                context = dict(robot_id=robot, relay_url=tunnel.url, generation=binding[2])

                def exchange(_, body):
                    op = body["op"]
                    allowed = {"read", "review_sn"}
                    if confirmation:
                        allowed.update({"correct_sn", "append", "wireless"})
                    if op not in allowed or body.get("sn", target) != target:
                        reject("超出本次核对范围，请重新连接。")
                    request = dict(body, action="factory-ledger", robot_id=robot)
                    if op in {"review_sn", "correct_sn"}:
                        request["identity_proof"] = conflict["proof"]
                    result = CollectorManager.request_over_ssh(tunnel.transport, request)
                    if result.get("robot_id") != robot:
                        reject("机器人编号已变化，请重新核对。")
                    return result

                live = exchange(context, dict(op="read", cycle_id=state["cycle_id"]))
                if ((live.get("header") or {}).get("sn"), live.get("installed_sn")) != pair:
                    reject("测试档案或采集端登记已变化，请重新连接。")
                # Local forwarded ports are ephemeral. Bind both rounds to this verified peer.
                result = inspect_serial(store, client, state, context, binding, confirmation,
                                        (tunnel.url, robot, "ros2"), exchange=exchange, live=live,
                                        review_scope=[address, pin, conflict["proof"]])
                if not result:
                    reject("未取得可核对的原编号，请重新连接。")
                return result
        except (ledger.LedgerSyncError, ledger.core.LedgerError):
            raise
        except ValueError as exc:
            reject(scrub(str(exc))[:360] + "。请核对最新台账及实机状态。")
        except OSError:
            reject("连接或文件读写中断，请检查台账与两侧登记后重新核对。")
