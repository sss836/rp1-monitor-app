"""Native station lifecycle. No client-selected target version, path, URL or command."""

from contextlib import contextmanager

from .collector_manager import CollectorManager, default_bundle_path
from .collector_release import DIGEST, bundled
from .collector_runtime import _observer_version
from .logging_setup import registry, scrub
from .ssh_transport import fingerprint, station_host_file

TARGET = bundled()["version"]
ACTIONS = {"install", "update", "repair", "start", "restart"}


def outdated(version):
    return _observer_version(version) < _observer_version(TARGET)


def projection(report):
    if not report:
        return None
    return {
        "plan": report["plan"],
        "version": report.get("version"),
        "target": TARGET,
        "healthy": report.get("healthy", False),
        "reason": scrub(report.get("reason", ""))[:320],
        "completed": report.get("completed"),
    }


def probe(transport, enrollment=None, robot=None):
    if not transport.is_active() or not transport.is_authenticated():
        raise ValueError("SSH 未认证，等待连接恢复")
    body = dict(action="maintenance-probe", release=bundled(), enrollment=enrollment)
    if robot:
        body["robot_id"] = robot
    report = CollectorManager.request_over_ssh(transport, body)
    if robot and report.get("plan") == "identity_conflict":
        raise ValueError("档案与采集端身份冲突，请在设备设置重新连接并核对")
    if (
        report.get("plan") not in ACTIONS | {"enroll", "newer", "defer", "healthy", "identity_conflict"}
        or not report.get("machine")
        or (robot and report.get("robot_id") != robot)
    ):
        raise ValueError("采集端身份或只读诊断回执无效")
    return report


def _same_peer(previous, current):
    if any(current.get(k) != previous.get(k) for k in ("robot_id", "machine", "sn")):
        raise ValueError("主控、系统、机器人编号或样品 SN 已变化，请重新连接核对")


def _recover(manager, conn):
    """Only re-authenticate the exact host of an existing live station session."""
    robot = conn.identity["robot_id"]
    if conn.reconnect_password is None:
        raise ValueError("SSH 会话已结束，请重新认证")
    known = station_host_file(manager.directory, robot)
    if known.is_symlink() or not known.is_file():
        raise ValueError("缺少机器人专属 SSH 指纹，请重新连接")
    with registry.using(conn.reconnect_password.get_secret_value()):
        try:
            other = manager.tunnel_factory(
                conn.target,
                conn.reconnect_password.get_secret_value(),
                known,
                ssh_port=conn.collector[1],
                collector_port=8891,
                required_key=conn.host_pin,
            )
        except ValueError as exc:
            if "密码不正确" in str(exc) or "指纹" in str(exc):
                conn.reconnect_password = None
            raise
    try:
        current = probe(other.transport, conn.enrollment, robot)
        _same_peer(conn.maintenance, current)
        # Keep the same loopback URL, existing relay and durable queues.
        with manager.state_lock:
            if manager.connections.get(robot) is not conn:
                raise ValueError("接收器已经切换")
            conn.tunnel.transport, other.transport = other.transport, conn.tunnel.transport
    finally:
        other.close()
    return current


@contextmanager
def _reserved(manager, robot):
    fleet = manager.recorder
    if fleet is None:
        raise ValueError("无法确认工位记录状态")
    with fleet.lock:
        if (
            fleet._closed
            or robot in fleet.upgrading
            or any(r.needs_work() for r in (fleet.legacy, fleet.recorders.get(robot)) if r)
        ):
            raise ValueError("工位记录或待写入任务尚未完成")
        fleet.upgrading.add(robot)
    try:
        yield
    finally:
        with fleet.lock:
            fleet.upgrading.discard(robot)


def install(manager, query):
    """A native caller may authorize only the plan seen on this relay generation."""
    robot = query.robot_id
    with manager.state_lock:
        conn = manager.connections.get(robot)
        if (
            not conn
            or not conn.maintenance
            or conn.relay_url != query.relay_url
            or conn.identity.get("source_kind") != "ros2"
            or not conn.scoped_host
            or conn.collector[2] != 8891
            or not conn.tunnel
        ):
            raise ValueError("未绑定当前 SSH 采集连接")
        if not conn.deploy_lock.acquire(blocking=False):
            return {"plan": "defer", "reason": "设备维护中，稍后复查"}
    try:
        previous = conn.maintenance
        transport = conn.tunnel.transport
        if not transport.is_active():
            current = _recover(manager, conn)
            conn.maintenance = current
            return projection(current)  # recheck in a separate pass before any writes
        if fingerprint(transport.get_remote_server_key()) != conn.host_pin:
            raise ValueError("SSH 主机指纹已变化")
        current = probe(transport, conn.enrollment, robot)
        _same_peer(previous, current)
        conn.maintenance = current
        plan = current["plan"]
        if query.approve != plan or plan not in ACTIONS or previous != current:
            return projection(current)
        with _reserved(manager, robot):
            with manager.state_lock:
                conn.maintaining = True

            def recheck():
                with manager.state_lock:
                    active = manager._authenticated_connection(
                        robot, query.relay_url, require_robo=False, maintenance=True
                    )
                    if (
                        active is not conn
                        or active.tunnel.transport is not transport
                        or not transport.is_authenticated()
                    ):
                        raise ValueError("维护期间 SSH 连接已变化")

            recheck()
            request = dict(
                action="maintenance-apply",
                robot_id=robot,
                before=current,
                release=bundled(),
                enrollment=conn.enrollment,
            )
            if plan in {"install", "repair", "update"}:
                uploader = CollectorManager(conn.target, "", manager.directory / "known_hosts")
                uploader.transport = transport
                uploaded = uploader._upload(default_bundle_path(), robot)
                if uploaded["bundle_sha256"] != DIGEST:
                    raise ValueError("上传包与当前发行摘要不同")
                request.update(uploaded)
            recheck()
            reply = CollectorManager.request_over_ssh(transport, request)
            recheck()
            _same_peer(current, reply)
            if (
                (
                    reply.get("completed"),
                    reply.get("plan"),
                    reply.get("version"),
                    reply.get("healthy"),
                )
                != (plan, "healthy", TARGET, True)
                or not reply.get("process")
                or reply.get("bundle_sha256") != DIGEST
            ):
                raise ValueError("采集端切换回执无效，等待复查")
            verified = probe(transport, None, robot)
            _same_peer(current, verified)
            if (
                verified.get("plan") != "healthy"
                or verified.get("version") != TARGET
                or verified.get("process") != reply["process"]
                or not verified.get("healthy")
                or verified.get("bundle_sha256") != DIGEST
            ):
                raise ValueError("新进程独立回读未通过")
            from .factory_client import FactoryClient

            live = FactoryClient(conn.tunnel.url, timeout=5).probe()
            if (live.get("robot_id"), live.get("source_kind")) != (robot, "ros2"):
                raise ValueError("SSH 隧道回读身份异常")
            conn.maintenance = verified
            conn.enrollment = None
            conn.robot_modified = True
            return projection(reply)
    finally:
        with manager.state_lock:
            conn.maintaining = False
        conn.deploy_lock.release()
