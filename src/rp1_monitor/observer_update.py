"""Only the reviewed observer shipped inside this PC release. No URL or file supplied by a peer."""

import hashlib

import httpx

from .collector_runtime import _observer_version

TARGET = "0.4.6+20261221.2"
DIGEST = "850057918b6a20cb2620814118de0feb229f729571655a43603ffb14c8672da3"


def outdated(version):
    return _observer_version(version) < _observer_version(TARGET)


def install(manager, query):
    from .collector_manager import CollectorManager, default_bundle_path
    from .factory_client import FactoryClient

    robot = query.robot_id
    if not outdated(query.version):
        raise ValueError("当前版本无需自动更新")
    bundle = default_bundle_path()
    if (
        not bundle
        or bundle.is_symlink()
        or hashlib.sha256(bundle.read_bytes()).hexdigest() != DIGEST
    ):
        raise ValueError("上位机内置采集包校验失败")
    with manager.state_lock:
        conn = manager._authenticated_connection(robot, query.relay_url, require_robo=False)
        if not conn.deploy_lock.acquire(blocking=False):
            return {"deferred": True}
        tunnel = conn.tunnel
    fleet = manager.recorder
    reserved = False
    try:
        with fleet.lock:
            if (
                fleet._closed
                or robot in fleet.upgrading
                or any(
                    recorder.needs_work()
                    for recorder in (fleet.legacy, fleet.recorders.get(robot))
                    if recorder
                )
            ):
                return {"deferred": True}
            fleet.upgrading.add(robot)
            reserved = True
        client = FactoryClient(tunnel.url, timeout=5)
        listing = client.list_segments()
        if (client.robot_id, client.source_kind) != (robot, "ros2"):
            raise ValueError("采集端身份已变化")
        if (
            listing.get("fault")
            or "active_segment_id" not in listing
            or listing["active_segment_id"]
            or any(item["state"] == "recording" for item in listing["segments"])
        ):
            return {"deferred": True}
        uploader = CollectorManager(conn.target, "", manager.directory / "known_hosts")
        uploader.transport = tunnel.transport
        receipt = uploader._upload(bundle, robot)
        if receipt["bundle_sha256"] != DIGEST:
            raise ValueError("采集包上传校验不匹配")
        with manager.state_lock:
            if (
                manager._authenticated_connection(robot, query.relay_url, require_robo=False)
                is not conn
            ):
                raise ValueError("连接已变化，未安装")
        result = CollectorManager.request_over_ssh(
            tunnel.transport,
            dict(
                action="auto-update",
                robot_id=robot,
                expected_sn=query.sn,
                expected_version=query.version,
                target_version=TARGET,
                **receipt,
            ),
        )
        if (
            result.get("robot_id"),
            result.get("sample_sn"),
            result.get("running"),
            result.get("version"),
            result.get("bundle_sha256"),
        ) != (robot, query.sn, True, TARGET, DIGEST):
            raise ValueError("重启后身份或安装回执未确认")
        # Check a fresh request through the same authenticated tunnel, not a cached frame.
        fresh = client.probe()
        if (fresh.get("robot_id"), fresh.get("source_kind")) != (robot, "ros2"):
            raise ValueError("新采集实例回读失败，请刷新状态")
        return {"robot_id": robot, "version": TARGET, "sn": query.sn, "reconnected": True}
    finally:
        if reserved:
            with fleet.lock:
                fleet.upgrading.discard(robot)
        conn.deploy_lock.release()


def request(context, version, sn):
    from .deploy_policy import station_headers
    from .factory_client import _local_url

    with httpx.Client(timeout=400, trust_env=False, follow_redirects=False) as client:
        res = client.post(
            _local_url(context["station_url"]) + "/api/v1/station/observer-update",
            headers=station_headers(context),
            json=dict(
                robot_id=context["robot_id"], relay_url=context["relay_url"], version=version, sn=sn
            ),
        )
    if res.status_code != 200:
        raise ValueError(res.json().get("detail") or "自动更新未确认")
    reply = res.json()
    if not reply.get("deferred") and (
        reply.get("version"),
        reply.get("sn"),
        reply.get("robot_id"),
        reply.get("reconnected"),
    ) != (TARGET, sn, context["robot_id"], True):
        raise ValueError("采集端更新回执校验失败")
    return reply
