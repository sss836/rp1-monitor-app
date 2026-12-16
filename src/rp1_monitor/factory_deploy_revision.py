"""Record a robot deployment observation in the existing per-SN test ledger."""
import json
import re
import shlex
from pathlib import Path
from uuid import uuid4

import httpx

from . import deploy_revision
from . import factory_ledger as core
from . import ledger_sync as ledger
from .deploy_policy import station_headers
from .factory_client import FactoryClient, _local_url

ROW = "SYS-001/deploy-version"
LABELS = {
    "git": "Git 检出", "git_dirty": "Git 基线，工作区有修改",
    "scp_manifest": "SCP 清单，已核对跟踪文件", "missing": "缺少 Git 信息或版本清单",
    "mismatch": "版本清单与文件不符或清单无效",
}


def validate(value):
    if not isinstance(value, dict):
        raise ValueError("部署版本回执格式无效")
    source = value.get("source")
    commit = value.get("commit_id")
    if source == "deb":
        configs = value.get("config_sha256")
        version = value.get("version")
        if (commit is not None or not isinstance(version, str)
                or not re.fullmatch(r"[0-9][a-zA-Z0-9.+:~-]{0,100}", version)
                or value.get("architecture") not in ("amd64", "arm64")
                or not isinstance(configs, dict) or set(configs) - {"rp1", "rp1_24dof"}
                or any(not isinstance(h, str) or not re.fullmatch(r"[a-f0-9]{64}", h) for h in configs.values())):
            raise ValueError("Deploy 软件包信息无效")
        return dict(source=source, commit_id=None, version=version,
                    architecture=value["architecture"], config_sha256=configs)
    if not isinstance(source, str) or source not in LABELS or (source in ("missing", "mismatch") and commit is not None):
        raise ValueError("无效的部署版本回执")
    if source not in ("missing", "mismatch") and not (isinstance(commit, str) and deploy_revision.OID.fullmatch(commit)):
        raise ValueError("部署版本回执缺少完整提交号")
    return {"source": source, "commit_id": commit}


def describe(value):
    if value and value.get("source") == "deb":
        return f"roboparty-deploy {value['version']} / {value['architecture']}（deb，提交号待复核）"
    return f"{value['commit_id'] or '未确认'}（{LABELS[value['source']]}）" if value else "未采集"


def read_ssh(tunnel, robot):
    identity = FactoryClient(tunnel.url, timeout=5).probe()
    if (identity.get("robot_id"), identity.get("source_kind")) != (robot, "ros2"):
        raise ValueError("机器人身份已变化，请重新连接")
    helper = Path(deploy_revision.__file__).read_text(encoding="utf-8")
    code = "__name__ = 'deploy_reader'\n" + helper + '\nprint(json.dumps(inspect(Path.home() / "roboparty_deploy")))'
    channel = tunnel.transport.open_session(timeout=6)
    try:
        channel.settimeout(125)
        channel.exec_command(shlex.join(["/usr/bin/timeout", "120", "/usr/bin/python3", "-I", "-B", "-c", code]))
        channel.shutdown_write()
        with channel.makefile("rb") as stream:
            data = stream.read(513)
        if len(data) > 512 or channel.recv_exit_status() != 0:
            raise ValueError("无法读取机器人部署仓库，请检查目录权限并重试")
        return validate(json.loads(data))
    finally:
        channel.close()


def request_read(context):
    if context.get("tunnel"):
        return read_ssh(context["tunnel"], context["robot_id"])
    with httpx.Client(timeout=135, trust_env=False, follow_redirects=False) as client:
        response = client.post(_local_url(context["station_url"]) + "/api/v1/station/deploy-revision",
                               headers=station_headers(context),
                               json={"robot_id": context["robot_id"], "relay_url": context["relay_url"]})
    result = response.json()
    if response.status_code != 200:
        raise ValueError(result.get("detail") or "工位后台无法读取部署版本")
    if result.get("robot_id") != context["robot_id"]:
        raise ValueError("部署版本回执与所选机器人不一致")
    return validate(result)


def capture_ssh(tunnel, robot, sn, capture_id):
    from .collector_manager import CollectorManager

    identity = FactoryClient(tunnel.url, timeout=5).probe()
    if (identity.get("robot_id"), identity.get("source_kind")) != (robot, "ros2"):
        raise ValueError("机器人身份已变化，请重新连接")
    return CollectorManager.request_over_ssh(tunnel.transport, {
        "action": "capture-deployment", "robot_id": robot, "sn": sn, "capture_id": capture_id,
    })


def request_capture(context, sn):
    capture_id = str(uuid4())
    robot = context["robot_id"]
    if context.get("tunnel"):
        result = capture_ssh(context["tunnel"], robot, sn, capture_id)
    else:
        with httpx.Client(timeout=165, trust_env=False, follow_redirects=False) as client:
            response = client.post(_local_url(context["station_url"]) + "/api/v1/station/deploy-revision/captures",
                                   headers=station_headers(context), json={"robot_id": robot, "sn": sn,
                                   "capture_id": capture_id, "relay_url": context["relay_url"]})
        if response.status_code == 404:
            raise ValueError("当前工位后台尚不支持机器人版本库，请使用新版工位后台")
        result = response.json()
        if response.status_code != 200:
            raise ValueError(result.get("detail") or "工位后台未确认机器人版本记录")
    value = validate(result)
    if ((result.get("robot_id"), result.get("sn"), result.get("capture_id")) != (robot, sn, capture_id)
            or result.get("saved_on_robot") is not (value["source"] in ("git", "scp_manifest"))):
        raise ValueError("部署版本回执与本次登记不匹配，请核对机器人后重新同步")
    return value


def current(store, sn):
    with store.lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_events'").fetchone():
            return None
    cycle = ledger.current_cycle(store, sn)[0]
    events = ledger.local_events(store, sn, cycle, where=" AND row_key='SYS-001/deploy-version'")
    state = core.project(events, cycle).get(ROW) or {}
    head = next((e for e in events if e["event_id"] == state.get("head")), {})
    if not head.get("summary"):
        return None
    value = head["summary"].get("deployment")
    try:
        return {**validate(value), "robot_id": value["robot_id"]}
    except (ValueError, KeyError, TypeError):
        return {"source": "mismatch", "commit_id": None, "robot_id": None}


def record(store, sn, robot, value, expected_cycle):
    value = validate(value)
    ledger.ensure(store)
    with store.lock:
        cycle, status, _ = ledger.current_cycle(store, sn)
        if cycle != expected_cycle or status == "CLOSED":
            raise ValueError("测试轮次已变更或已关闭，请重新同步台账")
        binding = store.sn_identity(sn)
        if binding and binding != {"robot_id": robot, "source_kind": "ros2"}:
            raise ValueError("当前 SN 已关联其他机器人")
        origin = ledger.origin_of(store)
        events = ledger.local_events(store, sn, cycle, where=" AND row_key='SYS-001/deploy-version'")
        state = core.project(events, cycle).get(ROW)
        observed = {**value, "robot_id": robot}
        prior = current(store, sn)
        if prior and prior.get("robot_id") not in (None, robot):
            raise ValueError("本轮部署记录来自另一台机器人，请核对 SN")
        if prior == observed:
            return
        event = core.make_event(sn=sn, cycle_id=cycle, row_key=ROW, kind="measurement",
                                verdict="通过" if value["source"] in ("git", "scp_manifest") else "待复核",
                                hlc=ledger.tick(store, origin, events), origin=origin,
                                parents=core.head_ids(state) if state else [],
                                summary={"deployment": observed, "row": {"source_kind": "ros2",
                                         "model_dof": store.model_dof(sn), "robot_id": robot}})
        ledger.save_events(store, [event], created_here=True)
