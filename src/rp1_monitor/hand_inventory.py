"""Only read DH116S identity over the authenticated, idle, native station tunnel."""

import threading

import httpx

from .deploy_policy import station_headers
from .dexhand_transport import observe
from .factory_client import FactoryClient, _local_url


def read(manager, query):
    robot = query.robot_id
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
                or any(r.needs_work() for r in (fleet.legacy, fleet.recorders.get(robot)) if r)
            ):
                return {"deferred": True}
            fleet.upgrading.add(robot)
            reserved = True
        client = FactoryClient(tunnel.url, timeout=4)
        listing = client.list_segments()
        if (
            (client.robot_id, client.source_kind) != (robot, "ros2")
            or listing.get("fault")
            or "active_segment_id" not in listing
            or listing["active_segment_id"]
            or any(i["state"] == "recording" for i in listing["segments"])
        ):
            return {"deferred": True}
        ctx = dict(connected=True, robot_id=robot, tunnel=tunnel)
        hands = {}
        for side in ("left", "right"):
            hands[side] = observe(ctx, "", side, threading.Event(), lambda _: None)
        with manager.state_lock:
            if (
                manager._authenticated_connection(robot, query.relay_url, require_robo=False)
                is not conn
            ):
                raise ValueError("已换机，未采用旧连接回执")
        return {"robot_id": robot, "hands": hands}
    finally:
        if reserved:
            with fleet.lock:
                fleet.upgrading.discard(robot)
        conn.deploy_lock.release()


def request(ctx):
    with httpx.Client(timeout=40, trust_env=False, follow_redirects=False) as client:
        reply = client.post(
            _local_url(ctx["station_url"]) + "/api/v1/station/hand-inventory",
            headers=station_headers(ctx),
            json={k: ctx[k] for k in ("robot_id", "relay_url")},
        )
        if reply.status_code != 200:
            raise ValueError("未能读取手部身份，请核对本机工位服务版本和机器人连接")
        result = reply.json()
        if not result.get("deferred") and result.get("robot_id") != ctx["robot_id"]:
            raise ValueError("工位机器人身份变化")
        return result
