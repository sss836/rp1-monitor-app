"""PC SSH/relay, recordings, and fixed native maintenance actions."""

import fcntl
import hmac
import json
import logging
import os
import secrets
import select as io_select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import Depends, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select

from . import __version__
from .backend import BackendSettings, create_app
from .cli import private_write
from .logging_setup import add_database_secret, configure, new_incident, registry, scrub
from .models import DeviceRegistration, PreviewFrame, RobotId
from .mtbf_events import MAX_COPY_BYTES
from .relay import RelaySettings, create_relay_app, read_json
from .ssh_transport import (
    HostKeyChanged,
    HostKeyRequired,
    PendingHostKeys,
    SshTunnel,
    check_host_key,
    fingerprint,
    parse_ssh_target,
    station_host_file,
)
from .storage import robots, token_digest

DEFAULT_PORT = 18980


def prepare_state(directory):
    directory = Path(directory).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.stat().st_mode & 0o077 or directory.stat().st_uid != os.getuid():
        raise ValueError("快捷连接目录必须归当前用户所有且权限为0700")
    marker = directory / "station-owner.json"
    if not marker.exists():
        if any(directory.iterdir()):
            raise ValueError("快捷连接只使用新的专用目录，拒绝接管已有数据库或运行目录")
        private_write(marker, '{"kind":"rp1-local-station","schema":1}\n')
    if json.loads(marker.read_text()) != {"kind": "rp1-local-station", "schema": 1}:
        raise ValueError("快捷连接目录身份不匹配")
    for name, content in [("viewer-token.txt", secrets.token_urlsafe(32)),
                          ("station-token.txt", secrets.token_urlsafe(32)),
                          ("devices.json", "[]")]:
        path = directory / name
        if not path.exists():
            private_write(path, content + "\n")
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError("快捷连接凭据文件必须为私有普通文件")
    return directory


class Enrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    robot_id: RobotId
    sn: str = Field(min_length=1, max_length=96)
    machine: str = Field(pattern=r"^[0-9a-f]{64}$")
    host_pin: str = Field(min_length=10, max_length=128)


class ConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(min_length=3, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=4096)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    collector_port: int = Field(default=8891, ge=1, le=65535)
    expected_robot_id: RobotId | None = None
    enrollment: Enrollment | None = None
    auto_reconnect: bool = False
    confirmed_fingerprint: str = Field(default="", max_length=128)
    previous_fingerprint: str = Field(default="", max_length=128)
    previous_address_fingerprint: str = Field(default="", max_length=128)


class DisconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    robot_id: RobotId | None = None


class NativeRobotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    robot_id: RobotId
    relay_url: str = Field(min_length=10, max_length=256)


class _JoyStream(StreamingResponse):
    """Close SSH even when the HTTP client disconnects between two yields."""

    def __init__(self, samples):
        self.samples = samples
        super().__init__(samples, media_type="application/x-ndjson")

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.samples.close()


class ObserverUpdateRequest(NativeRobotRequest):
    approve: Literal["install", "repair", "update", "start", "restart"] | None = None


class WifiInventoryRequest(NativeRobotRequest):
    image: dict[str, str | None] = Field(max_length=3)
    scan: bool


class WifiImageRequest(NativeRobotRequest):
    stream_id: str = Field(min_length=1, max_length=128)


class DeploymentCaptureRequest(NativeRobotRequest):
    sn: str = Field(min_length=1, max_length=96)
    capture_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


class FactoryLatestRequest(NativeRobotRequest):
    sn: str | None = Field(default=None, min_length=1, max_length=96)
    entries: list[dict] = Field(default_factory=list, max_length=128)


class FactoryLedgerRequest(NativeRobotRequest):
    op: Literal["read", "bind", "append", "note_submission", "wireless", "interactive_head", "review_sn", "correct_sn"] = "read"
    source_sn: str | None = Field(default=None, min_length=1, max_length=64)
    proof: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    review_archive_change: bool = False
    sn: str | None = Field(default=None, min_length=1, max_length=96)
    cycle_id: str | None = Field(default=None, min_length=3, max_length=110)
    expected_archive_id: str | None = Field(default=None, max_length=64)
    expected_hw_fingerprint: str | None = Field(default=None, max_length=128)
    expected_os_instance_id: str | None = Field(default=None, max_length=128)
    reset: bool = False
    bound_by: str | None = Field(default=None, max_length=128)
    events: list[dict] = Field(default_factory=list, max_length=256)
    submission: dict | None = Field(default=None, max_length=8)


class MtbfJournalRequest(NativeRobotRequest):
    prefix: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    op: Literal["read", "append"] = "read"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=1000, ge=1, le=2000)
    events: list[dict] = Field(default_factory=list, max_length=256)


class MtbfRunRequest(NativeRobotRequest):
    offline_version: Literal[1] | None = None
    op: Literal["list", "start", "end", "mark", "save", "history", "task"] = "list"
    offset: int = Field(default=0, ge=0)
    copy_kind: Literal["incident", "run"] | None = None
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    length: int | None = Field(default=None, ge=1, le=MAX_COPY_BYTES)
    run: dict | None = Field(default=None, max_length=9)
    segment_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    reason: Literal["normal", "interrupted"] = "normal"


class MotorParameterRequest(NativeRobotRequest):
    request: dict = Field(max_length=12)
    sudo_password: SecretStr = Field(min_length=1, max_length=4096)


class MotorFirmwareRequest(NativeRobotRequest):
    request: dict = Field(max_length=8)
    sudo_password: SecretStr = Field(min_length=1, max_length=4096)


class LightTestRequest(NativeRobotRequest):
    sudo_password: SecretStr | None = Field(default=None, min_length=1, max_length=4096)


class BmsRecoveryRequest(NativeRobotRequest):
    sudo_password: SecretStr = Field(min_length=1, max_length=4096)


@dataclass
class StationConnection:
    tunnel: object
    identity: dict
    target: str
    collector: tuple
    relay_server: object = None
    relay_thread: object = None
    relay_url: str = ""
    deploy_lock: object = field(default_factory=threading.Lock)
    scoped_host: bool = False
    maintenance: dict | None = None
    enrollment: dict | None = None
    host_pin: str = ""
    robot_modified: bool = False
    maintaining: bool = False
    reconnect_password: SecretStr | None = field(default=None, repr=False)


class StationManager:
    def __init__(self, directory, central_url, store, tunnel_factory=None):
        self.directory, self.central_url, self.store = directory, central_url, store
        self.tunnel_factory = tunnel_factory or SshTunnel.connect
        self.lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.connections = {}
        self.selected_robot_id = None
        self.recorder = None

    def _selected_connection(self):
        with self.state_lock:
            return self.connections.get(self.selected_robot_id)

    # Keep the original single-connection attributes as the latest selected projection.
    @property
    def tunnel(self):
        connection = self._selected_connection()
        return connection.tunnel if connection else None

    @property
    def relay_server(self):
        connection = self._selected_connection()
        return connection.relay_server if connection else None

    @property
    def relay_thread(self):
        connection = self._selected_connection()
        return connection.relay_thread if connection else None

    @property
    def identity(self):
        connection = self._selected_connection()
        return connection.identity if connection else None

    @property
    def target(self):
        connection = self._selected_connection()
        return connection.target if connection else ""

    @property
    def relay_url(self):
        connection = self._selected_connection()
        return connection.relay_url if connection else ""

    def _projection(self, connection):
        maintenance = None
        if connection and connection.maintenance:
            from .observer_update import projection
            maintenance = projection(connection.maintenance)
        connected = bool(connection and connection.tunnel and connection.tunnel.transport.is_active())
        return {"connected": connected, "robot": dict(connection.identity) if connection else None,
                "scoped_host": bool(connection and connection.scoped_host),
                "target": connection.target if connection else "",
                "ssh_port": connection.collector[1] if connection else None,
                "collector_port": connection.collector[2] if connection else None,
                "relay_url": connection.relay_url if connection else "",
                "central_url": self.central_url, "mode": "local_station",
                "maintenance": maintenance,
                "robot_modified": bool(connection and connection.robot_modified)}

    def status(self, robot_id=None):
        with self.state_lock:
            connection = self.connections.get(robot_id if robot_id is not None else self.selected_robot_id)
            return {**self._projection(connection),
                    "connections": [self._projection(item) for item in self.connections.values()]}

    def _stage_peer_key(self, pending, query, address, key, robot_id):
        """Keep the address and robot pins in sync without taking over a different robot."""
        import paramiko

        if query.expected_robot_id and not query.previous_fingerprint:
            return
        peer = pending.stage(station_host_file(self.directory, None if query.expected_robot_id else robot_id))
        keys = paramiko.HostKeys(str(peer)) if peer.exists() else paramiko.HostKeys()
        known = keys.lookup(address)
        if known and keys.check(address, key):
            return
        previous = query.previous_address_fingerprint or query.previous_fingerprint
        same_old = known and len(known) == 1 and fingerprint(next(iter(known.values()))) == previous
        if query.previous_address_fingerprint and not same_old:
            raise ValueError("确认期间地址指纹已变化，请重新连接并核对")
        if query.expected_robot_id and known and not same_old:
            # Another robot can share the wire. Never replace a different address pin.
            return
        try:
            if check_host_key(keys, address, key, fingerprint(key),
                              previous=previous if same_old else ""):
                keys.save(str(peer))
        except HostKeyChanged as exc:
            # The address was verified, but this robot has an independent older pin.
            exc.robot_id = robot_id
            raise

    def _release_offline_receiver(self, connection):
        """Retire an idle, dead tunnel only after the replacement has been verified."""
        robot_id = connection.identity["robot_id"]
        if self._projection(connection)["connected"] or connection.deploy_lock.locked():
            raise ValueError(f"{robot_id} 仍在线或正在操作，未切换后台连接")
        if self.recorder and self.recorder.state(robot_id)["active"]:
            raise ValueError(f"{robot_id} 仍在记录，未切换后台连接")
        if connection.relay_server:
            runtime = connection.relay_server.config.app.state.runtime
            status = runtime.spool.status()
            if status["pending_windows"] or status["review_windows"] or runtime.board_journal.pending():
                raise ValueError(f"{robot_id} 仍有待上传或待核对的数据，请先核对旧后台连接")
        self._stop_connection(connection)

    def connect(self, query):
        _, host = parse_ssh_target(query.target)
        if query.previous_address_fingerprint and not (query.expected_robot_id and query.previous_fingerprint):
            raise ValueError("请先核对机器人编号和新旧主机指纹")
        collector = (host.lower(), query.ssh_port, query.collector_port)
        if not self.lock.acquire(blocking=False):
            raise ValueError("已有连接任务，请等待完成后再操作")
        candidate = connection = None
        pending_trust = None
        offline = None
        try:
            with self.state_lock:
                for item in self.connections.values():
                    if item.collector == collector and not self._projection(item)["connected"]:
                        offline = item
                        continue
                    if item.collector == collector or (query.previous_fingerprint and item.collector[:2] == collector[:2]):
                        raise ValueError(f"该采集端已有连接（{item.identity['robot_id']}）。请在原窗口的设备设置断开该后台连接，再切换连接。机器人上的运控记录继续。")
            trusted = station_host_file(self.directory, query.expected_robot_id)
            pending_trust = PendingHostKeys(self.directory)
            key_file = pending_trust.stage(trusted)
            candidate = self.tunnel_factory(
                query.target, query.password.get_secret_value(), key_file,
                ssh_port=query.ssh_port, collector_port=query.collector_port,
                confirmed_fingerprint=query.confirmed_fingerprint,
                previous_fingerprint=query.previous_fingerprint,
            )
            maintenance = enrollment = None
            host_pin = ""
            if (query.collector_port == 8891 and key_file.is_file()
                    and (query.auto_reconnect or self.store.engine.dialect.name == "postgresql")):
                from .observer_update import probe

                host_pin = fingerprint(candidate.transport.get_remote_server_key())
                if query.enrollment:
                    enrollment = query.enrollment.model_dump()
                    if enrollment["host_pin"] != host_pin:
                        raise ValueError("登记期间 SSH 主机指纹变化，未安装")
                maintenance = probe(candidate.transport, enrollment)
                if maintenance["plan"] == "identity_conflict":
                    robot = maintenance["robot_id"]
                    reason = ""
                    if query.expected_robot_id and query.expected_robot_id != robot:
                        reason = "请先核对本窗口指定的机器人编号和 SSH 地址"
                    elif enrollment or offline or robot in self.connections:
                        reason = "请先核对原连接、已保存的记录和登记状态"
                    elif self.store.engine.dialect.name != "postgresql":
                        reason = "请先配置 PostgreSQL 长期历史库"
                    else:
                        address = host if query.ssh_port == 22 else f"[{host}]:{query.ssh_port}"
                        self._stage_peer_key(pending_trust, query, address,
                                             candidate.transport.get_remote_server_key(), robot)
                    incident = new_incident()
                    logging.getLogger("rp1.station").warning("station.identity_conflict", extra={
                        "code": "E-STATION-IDENTITY", "incident": incident, "robot_id": robot})
                    # The finally block closes the candidate and discards staged trust.
                    return dict(status="identity_conflict", conflict=maintenance, host_pin=host_pin,
                                blocked=reason, incident=incident)
                if self.store.engine.dialect.name != "postgresql":
                    raise ValueError("SSH 只读诊断已完成。真机维护前需配置 PostgreSQL 长期历史库")
                if maintenance["plan"] == "enroll":
                    if enrollment:
                        raise ValueError("首次登记期间主控身份已变化")
                    return {"status": "enrollment_required", "machine": maintenance["machine"],
                            "robot_id": maintenance.get("robot_id") or query.expected_robot_id,
                            "host_pin": host_pin}
                if enrollment and (maintenance.get("robot_id"), maintenance.get("sn"), maintenance.get("machine")) != (
                        enrollment["robot_id"], enrollment["sn"].strip(), enrollment["machine"]):
                    raise ValueError("新机登记信息已变化，未安装")
                identity = {"robot_id": maintenance["robot_id"], "source_kind": "ros2"}
            if not maintenance or maintenance["healthy"]:
                try:
                    with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
                        report = read_json(client, "GET", candidate.url + "/api/v1/doctor")
                        frame = PreviewFrame.model_validate(report["snapshot"])
                except (httpx.HTTPError, ValueError, KeyError):
                    if not maintenance:
                        raise ValueError("SSH已连接，但未读到正确采集端；请确认机器人监听程序已开启及8891端口") from None
                    maintenance = dict(maintenance, healthy=False, reason="预览暂时不可用，等待复查")
                else:
                    actual = {"robot_id": frame.robot_id, "source_kind": frame.source_kind}
                    if frame.upload.get("stage") != "robot_buffer" or (maintenance and identity != actual):
                        raise ValueError("目标端口不是本项目机器人采集端或身份不符")
                    identity = actual
            if query.expected_robot_id and identity["robot_id"] != query.expected_robot_id:
                raise ValueError(f"当前连接为 {identity['robot_id']}，本窗口指定 {query.expected_robot_id}；请核对机器人。")
            with self.state_lock:
                existing = self.connections.get(identity["robot_id"])
                if existing is not None and existing is not offline:
                    raise ValueError("该机器人已有连接，请先断开原连接，避免两个接收器争用摘要")
            if self.store.engine.dialect.name != "postgresql" and identity["source_kind"] == "ros2":
                raise ValueError("真机数据应统一写入PostgreSQL，请先配置长期历史库；旧SQLite历史保留，不会迁移或删除")
            # Protect the already deployed local receiver from a second ACK consumer.
            with httpx.Client(timeout=0.5, trust_env=False, follow_redirects=False) as client:
                for port in (18972, 8892):
                    try:
                        other = read_json(client, "GET", f"http://127.0.0.1:{port}/api/v1/doctor")["snapshot"]
                    except (httpx.HTTPError, ValueError, KeyError, TypeError):
                        continue
                    if (other.get("robot_id"), other.get("source_kind"), other.get("upload", {}).get("stage")) == (
                        identity["robot_id"], identity["source_kind"], "upper_computer"
                    ):
                        raise ValueError(f"本机已有该机器人的relay（{port}），请连接已有relay；迁移前先保留并交完旧队列，避免两个接收器争用摘要")
            devices = json.loads((self.directory / "devices.json").read_text())
            device = next((d for d in devices if d["robot_id"] == identity["robot_id"]), None)
            if device and device["source_kind"] != identity["source_kind"]:
                raise ValueError("同一机器人编号的数据来源改变，拒绝混入已有历史")
            with self.store.engine.connect() as database:
                registered = database.execute(select(robots.c.token_digest, robots.c.source_kind).where(
                    robots.c.robot_id == identity["robot_id"])).first()
            if registered and registered.source_kind != identity["source_kind"]:
                raise ValueError("同一机器人编号的数据来源改变，拒绝混入已有历史")
            if registered and (not device or registered.token_digest != token_digest(device["token"])):
                raise ValueError("PostgreSQL已有该机器人登记，但本机缺少匹配设备凭据；请复用既有relay或由管理员导入绑定凭据，不会自动覆盖")
            if key_file.exists():
                address = host if query.ssh_port == 22 else f"[{host}]:{query.ssh_port}"
                self._stage_peer_key(pending_trust, query, address,
                                     candidate.transport.get_remote_server_key(), identity["robot_id"])
            if offline is not None:
                self._release_offline_receiver(offline)
            if device is None:
                registration = DeviceRegistration(
                    **identity, name=identity["robot_id"], token=secrets.token_urlsafe(32),
                )
                device = registration.model_dump(mode="json", exclude={"token"})
                device["token"] = registration.token.get_secret_value()
                devices.append(device)
                with tempfile.NamedTemporaryFile(mode="w", dir=self.directory, prefix="devices-", suffix=".tmp", delete=False) as stream:
                    stream.write(json.dumps(devices, ensure_ascii=False) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                Path(stream.name).replace(self.directory / "devices.json")
            self.store.configure([device], authoritative=False)
            # A later address change must not change the key used by an active robot's tools.
            connection = StationConnection(candidate, identity, query.target.strip(), collector,
                                           scoped_host=key_file.exists(), maintenance=maintenance,
                                           host_pin=host_pin, enrollment=enrollment,
                                           reconnect_password=query.password if maintenance and query.auto_reconnect else None)
            candidate = None
            try:
                self._start_relay(connection, device)
                pending_trust.commit()
            except Exception:
                try:
                    self._stop_connection(connection)
                except Exception:
                    # A receiver still exiting remains reserved; never start another ACK consumer.
                    with self.state_lock:
                        self.connections[identity["robot_id"]] = connection
                    raise
                raise
            with self.state_lock:
                self.connections[identity["robot_id"]] = connection
                self.selected_robot_id = identity["robot_id"]
            return {"status": "connected", **self.status(identity["robot_id"])}
        finally:
            if candidate:
                candidate.close()
            if pending_trust:
                pending_trust.close()
            self.lock.release()

    def _start_relay(self, connection, device):
        import uvicorn

        cache_root = self.directory / "relay"
        state_dir = cache_root / device["robot_id"]
        if (cache_root.resolve() != self.directory.resolve() / "relay"
                or state_dir.resolve().parent != cache_root.resolve()):
            raise ValueError("relay缓存目录必须位于本机专用目录内")
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
            connection.relay_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_relay_app(RelaySettings(
                robot_id=device["robot_id"], source_kind=device["source_kind"],
                collector_url=connection.tunnel.url, backend_url=self.central_url, token=device["token"],
                state_dir=state_dir,
                cache_bytes=256 * 1024**2, reserve_bytes=512 * 1024**2,
            ))
            connection.relay_server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
            connection.relay_thread = threading.Thread(
                target=connection.relay_server.run, kwargs={"sockets": [sock]}, daemon=True,
            )
            connection.relay_thread.start()
            deadline = time.monotonic() + 8
            while not connection.relay_server.started:
                if not connection.relay_thread.is_alive() or time.monotonic() > deadline:
                    raise ValueError("电脑relay启动失败，请查看快捷连接日志")
                time.sleep(0.05)
        except Exception:
            sock.close()
            raise

    def _stop_connection(self, connection=None):
        connection = connection or self._selected_connection()
        if connection is None:
            return
        if not connection.deploy_lock.acquire(blocking=False):
            raise ValueError("机器人操作尚未结束，不能中断其SSH连接；请等待操作回执")
        try:
            self._close_connection(connection)
        finally:
            connection.deploy_lock.release()

    def _close_connection(self, connection):
        connection.reconnect_password = None
        if connection.relay_server:
            connection.relay_server.should_exit = True
            if connection.relay_thread:
                connection.relay_thread.join(timeout=20)
                if connection.relay_thread.is_alive():
                    raise ValueError("旧relay仍在退出，请稍后重试；未启动第二个接收器")
            connection.relay_server = connection.relay_thread = None
        if connection.tunnel:
            connection.tunnel.close()
            connection.tunnel = None
        robot_id = connection.identity["robot_id"]
        with self.state_lock:
            if self.connections.get(robot_id) is connection:
                del self.connections[robot_id]
            if self.selected_robot_id == robot_id:
                self.selected_robot_id = next(reversed(self.connections), None)

    def _authenticated_connection(self, robot_id, relay_url, *, require_robo=True, maintenance=False):
        connection = self.connections.get(robot_id)
        if connection and getattr(connection, "maintaining", False) and not maintenance:
            raise ValueError("正在维护受管采集端，请等待复查结束")
        if (not connection or connection.relay_url != relay_url or connection.identity.get("source_kind") != "ros2"
                or not connection.tunnel or not connection.tunnel.transport.is_active()
                or (require_robo and parse_ssh_target(connection.target)[0] != "robo")):
            raise ValueError("所选实机没有匹配的已认证SSH连接，请在设备设置重新连接")
        return connection

    def factory_latest(self, query, *, include_version=False):
        from .collector_manager import CollectorManager
        from .factory_client import FactoryClient

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url, require_robo=False)
            tunnel = connection.tunnel
        identity = FactoryClient(tunnel.url, timeout=5).probe()
        if (identity.get("robot_id"), identity.get("source_kind")) != (query.robot_id, "ros2"):
            raise ValueError("采集端的机器人身份或来源已变更，请重新连接后读取测试结果")
        result = CollectorManager.request_over_ssh(tunnel.transport, {
            "action": "factory-latest", "robot_id": query.robot_id, "sn": query.sn, "entries": query.entries,
            "include_version": include_version,
        })
        if (result.get("robot_id") != query.robot_id or (query.sn is not None and result.get("sn") != query.sn)
                or "sn" not in result or not isinstance(result.get("entries"), list)):
            raise ValueError("机器人返回的测试结果身份或格式不匹配")
        return result

    def wifi_image(self, query):
        from .wifi_session import read_image_ssh

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            tunnel = connection.tunnel
        env = read_image_ssh(tunnel, query.robot_id, query.stream_id)
        with self.state_lock:
            if self.connections.get(query.robot_id) is not connection or connection.tunnel is not tunnel:
                raise ValueError("镜像读取期间连接已变化")
        return dict(robot_id=query.robot_id, stream_id=query.stream_id, environment=env)

    def wifi_inventory(self, query):
        import threading

        from .wifi_session import run

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            tunnel = connection.tunnel
        context = dict(connected=True, robot_id=query.robot_id, tunnel=tunnel)
        request = dict(action="scan" if query.scan else "inventory", image=query.image)
        data = dict(robot_id=query.robot_id, image=query.image)
        run(context, request, "", data, threading.Event(), threading.Event(), lambda *args: None)
        with self.state_lock:
            if self.connections.get(query.robot_id) is not connection or connection.tunnel is not tunnel:
                raise ValueError("扫描期间机器人连接已变化，请重试")
        return data

    def head_main_read(self, query, *, pings=False):
        from .head_network import ping_main
        from .head_versions import read_ssh

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url, require_robo=False)
            tunnel = connection.tunnel
        data = ping_main(tunnel, query.robot_id) if pings else read_ssh(tunnel, query.robot_id)
        with self.state_lock:
            if self.connections.get(query.robot_id) is not connection or connection.tunnel is not tunnel:
                raise ValueError("读取期间主控连接已变化，请重新读取")
        return {"robot_id": query.robot_id, "pings" if pings else "versions": data}

    def head_main_joy(self, query):
        from .head_gamepad_io import ssh_samples

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            tunnel = connection.tunnel

        def stream():
            from contextlib import closing

            try:
                with closing(ssh_samples(tunnel, query.robot_id)) as samples:
                    for sample in samples:
                        with self.state_lock:
                            now = self._authenticated_connection(query.robot_id, query.relay_url)
                            if now is not connection or now.tunnel is not tunnel:
                                raise ValueError("手柄监听期间主控连接已变化")
                        yield json.dumps(dict(robot_id=query.robot_id, sample=sample)) + "\n"
            except Exception:
                incident = new_incident()
                logging.getLogger("rp1.station").exception("head_main_joy", extra={"incident": incident})
                yield json.dumps(dict(robot_id=query.robot_id, error=incident)) + "\n"
        return stream()

    def deploy_revision(self, query):
        from .factory_deploy_revision import capture_ssh, read_ssh

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url, require_robo=False)
            tunnel = connection.tunnel
        if isinstance(query, DeploymentCaptureRequest):
            revision = capture_ssh(tunnel, query.robot_id, query.sn, query.capture_id)
        else:
            revision = read_ssh(tunnel, query.robot_id)
        with self.state_lock:
            if self.connections.get(query.robot_id) is not connection or connection.tunnel is not tunnel:
                raise ValueError("读取期间机器人连接已变化，请重试")
        return {**revision, "robot_id": query.robot_id}

    def factory_ledger(self, query):
        """Schema 2 robot archive: header with identity plus content-addressed test events."""
        from .collector_manager import CollectorManager
        from .factory_client import FactoryClient

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url, require_robo=False)
            tunnel = connection.tunnel
        identity = FactoryClient(tunnel.url, timeout=5).probe()
        if (identity.get("robot_id"), identity.get("source_kind")) != (query.robot_id, "ros2"):
            raise ValueError("采集端的机器人身份或来源已变更，请重新连接后读取测试档案")
        request = {"action": "factory-ledger", "robot_id": query.robot_id, "op": query.op}
        for key in ("sn", "cycle_id", "expected_archive_id", "bound_by", "submission", "source_sn", "proof",
                    "expected_hw_fingerprint", "expected_os_instance_id"):
            if getattr(query, key) is not None:
                request[key] = getattr(query, key)
        if query.op != "read":
            request["expected_archive_id"] = query.expected_archive_id
        if query.op in ("append", "wireless", "interactive_head"):
            request["events"] = query.events
        if query.op in ("review_sn", "correct_sn") and query.review_archive_change:
            request["review_archive_change"] = True
        if query.reset:
            request["reset"] = True
        result = CollectorManager.request_over_ssh(tunnel.transport, request)
        if result.get("robot_id") != query.robot_id or not isinstance(result.get("events"), list):
            raise ValueError("机器人返回的测试档案身份或格式不匹配")
        return result

    def _mtbf_tunnel(self, query):
        from .factory_client import FactoryClient

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url, require_robo=False)
            tunnel = connection.tunnel
        identity = FactoryClient(tunnel.url, timeout=5).probe()
        if (identity.get("robot_id"), identity.get("source_kind")) != (query.robot_id, "ros2"):
            raise ValueError("采集端的机器人身份或来源已变更，请重新连接后再操作MTBF运行记录")
        return tunnel

    def mtbf_journal(self, query):
        """The robot's MTBF run journal over SSH; works whether or not a run is active."""
        from .collector_manager import CollectorManager

        tunnel = self._mtbf_tunnel(query)
        request = {"action": "mtbf-journal", "robot_id": query.robot_id, "op": query.op,
                   "offset": query.offset, "limit": query.limit}
        if query.op == "read" and query.prefix:
            request["prefix"] = query.prefix
        if query.op == "append":
            request["events"] = query.events
        result = CollectorManager.request_over_ssh(tunnel.transport, request)
        if (result.get("robot_id") != query.robot_id or not isinstance(result.get("events"), list)
                or not isinstance(result.get("total"), int)):
            raise ValueError("机器人返回的MTBF运行日志身份或格式不匹配")
        return result

    def mtbf_runs(self, query):
        if query.op not in {"start", "task"}:
            return self._mtbf_runs(query)
        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url, require_robo=False)
            if not connection.deploy_lock.acquire(blocking=False):
                raise ValueError("采集端正在复查或维护，请稍后开始 MTBF 记录")
        try:
            return self._mtbf_runs(query)
        finally:
            connection.deploy_lock.release()

    def _mtbf_runs(self, query):
        """Start, end or list run segments on the observer; ending never stops a policy."""
        from .mtbf_sync import RobotMtbfClient

        tunnel = self._mtbf_tunnel(query)
        client = RobotMtbfClient(tunnel.url)
        if query.op == "history":
            return client.incident_page(query.robot_id, query.offset)
        if query.op == "save":
            return client.save_copy(query.robot_id, query.segment_id, query.copy_kind, query.sha256, query.length,
                                    self.directory / "mtbf-evidence")
        if query.op == "mark":
            return client.mark(query.robot_id)
        if query.op == "task":
            if not query.segment_id or not query.run or query.run.get("robot_id") != query.robot_id:
                raise ValueError("任务与实机不匹配")
            return client.task(query.segment_id, query.run)
        if query.op == "start":
            if not query.run:
                raise ValueError("开始运行段需要计划、动作和场景")
            from .collector_manager import CollectorManager

            installed = CollectorManager.request_over_ssh(tunnel.transport, {"action": "status", "robot_id": query.robot_id})
            bound = installed.get("sample_sn")
            if bound and query.run.get("sn") and query.run["sn"].strip() != bound:
                raise ValueError("现场采集端登记的 SN 与本次样品不一致，请核对机器人铭牌")
            from .mtbf_result import DAILY
            offline = query.run.get("plan_code") != DAILY
            if offline:
                if not bound or client.runs().get("offline_version") != 1:
                    raise ValueError("请先更新并启动随包采集端，核对已登记 SN，再开始 MTBF 离线任务")
                ready = CollectorManager.request_over_ssh(tunnel.transport, {"action": "mtbf-boot",
                    "robot_id": query.robot_id, "sn": bound})
                if ready.get("ready") is not True:
                    raise ValueError("机器人开机续记未就绪")
            return client.start({**query.run, "sn": bound or query.run.get("sn", "")}, offline=offline)
        if query.op == "end":
            if not query.segment_id:
                raise ValueError("结束运行段需要运行段编号")
            if (not query.run or set(query.run) != {"plan_code", "sn"}
                    or not all(isinstance(v, str) for v in query.run.values())):
                raise ValueError("结束记录前请同步核对计划、样品和当前运行段")
            return client.end(query.segment_id, query.reason, target=query.run)
        return client.runs()

    def deploy_connection(self, robot_id, relay_url):
        from .factory_client import FactoryClient

        with self.state_lock:
            connection = self._authenticated_connection(robot_id, relay_url)
            tunnel, target = connection.tunnel, connection.target
        identity = FactoryClient(tunnel.url).probe()
        if identity.get("robot_id") != robot_id or identity.get("source_kind") != "ros2":
            raise ValueError("已有SSH连接的采集身份已变化，未发送启动命令")
        channel = tunnel.transport.open_session(timeout=5)
        try:
            channel.get_pty(term="xterm", width=120, height=32)
        finally:
            channel.close()
        return dict(robot_id=robot_id, source_kind="ros2", target=target, ssh_reused=True)

    def motor_parameters(self, query):
        from .motor_parameters import perform
        from .motor_parameters_remote import validate_request

        request = validate_request(query.request)
        if request["robot_id"] != query.robot_id:
            raise ValueError("参数请求机器人身份不匹配")
        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            if not connection.deploy_lock.acquire(blocking=False):
                raise ValueError("已有电机维护任务进行中，请等待结果")
        try:
            context = dict(robot_id=query.robot_id, target=connection.target, tunnel=connection.tunnel)
            return perform(context, query.sudo_password.get_secret_value(), request)
        finally:
            connection.deploy_lock.release()

    def motor_firmware(self, query):
        from .motor_firmware import perform
        from .motor_firmware_remote import validate_request

        request = validate_request(query.request)
        if request["robot_id"] != query.robot_id:
            raise ValueError("固件请求机器人身份不匹配")
        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            if not connection.deploy_lock.acquire(blocking=False):
                raise ValueError("已有电机维护任务进行中，请等待结果")
        try:
            context = dict(robot_id=query.robot_id, target=connection.target, tunnel=connection.tunnel)
            return perform(context, query.sudo_password.get_secret_value(), request)
        finally:
            connection.deploy_lock.release()

    def light_test(self, query):
        from .factory_client import FactoryClient

        password = query.sudo_password.get_secret_value() if query.sudo_password else None
        if password and any(char in password for char in "\r\n"):
            raise ValueError("请输入单行sudo密码")
        light_command = "/usr/bin/robopi-ws2812 solid 80 80 80"
        command = (
            "LC_ALL=C sudo -S -p RP1_LIGHT_SUDO: -- " if password else "LC_ALL=C sudo -n -- "
        ) + light_command
        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            if not connection.deploy_lock.acquire(blocking=False):
                raise ValueError("已有机器人操作进行中，请等待结果")
        try:
            tunnel = connection.tunnel
            identity = FactoryClient(tunnel.url, timeout=5).probe()
            if (identity.get("robot_id"), identity.get("source_kind")) != (query.robot_id, "ros2"):
                raise ValueError("采集身份已变化，未发送点灯命令")
            channel = tunnel.transport.open_session(timeout=5)
            deadline = time.monotonic() + 8
            timeout = threading.Timer(8, channel.close)
            timeout.daemon = True
            timeout.start()
            try:
                channel.set_combine_stderr(True)
                channel.exec_command(command)
                if password:
                    channel.sendall((password + "\n").encode())
                    channel.shutdown_write()
                output = bytearray()
                while time.monotonic() < deadline:
                    if channel.recv_ready():
                        output.extend(channel.recv(4096))
                        if len(output) > 16 * 1024:
                            raise ValueError("点灯回执超过上限，请检查灯板工具")
                    elif channel.exit_status_ready():
                        break
                    else:
                        time.sleep(0.02)
                if not channel.exit_status_ready() or time.monotonic() >= deadline:
                    raise ValueError("点灯命令回执超时，请检查灯板和SSH连接")
                code = channel.recv_exit_status()
                if code == -1:
                    raise ValueError("点灯命令回执中断，请检查SSH连接")
                if code != 0:
                    if not password and b"sudo: a password is required" in output.splitlines():
                        return {"robot_id": query.robot_id, "status": "password_required"}
                    raise ValueError(f"点灯命令失败（退出码 {code}），请核对sudo权限和灯板驱动")
            finally:
                timeout.cancel()
                channel.close()
            return {"robot_id": query.robot_id, "status": "command_sent"}
        finally:
            connection.deploy_lock.release()

    def bms_recovery(self, query):
        from .bms_recovery import run_recovery

        with self.state_lock:
            connection = self._authenticated_connection(query.robot_id, query.relay_url)
            if not connection.deploy_lock.acquire(blocking=False):
                raise ValueError("已有机器人维护任务进行中，请等待回执。")
        try:
            return run_recovery(connection.tunnel, query.robot_id, query.sudo_password.get_secret_value())
        finally:
            connection.deploy_lock.release()

    def disconnect(self, robot_id=None):
        with self.lock:
            with self.state_lock:
                if robot_id is None:
                    if len(self.connections) > 1:
                        raise ValueError("存在多个机器人连接，请指定要断开的robot_id")
                    connection = next(iter(self.connections.values()), None)
                else:
                    connection = self.connections.get(robot_id)
                    if connection is None:
                        raise ValueError("指定机器人没有本机连接")
            self._stop_connection(connection)

    def close(self):
        """Shutdown explicitly closes every managed receiver, even if another cannot exit."""
        with self.lock:
            with self.state_lock:
                connections = list(self.connections.values())
            errors = []
            for connection in connections:
                try:
                    self._stop_connection(connection)
                except Exception as exc:
                    errors.append(exc)
            if errors:
                raise errors[0]

    def display_connected(self, robot_id):
        with self.state_lock:
            connection = self.connections.get(robot_id)
            if not (self._projection(connection)["connected"] and connection.relay_server):
                return False
            server = connection.relay_server
        return server.config.app.state.runtime.display_connected()

    def recording_source(self, robot_id=None):
        with self.state_lock:
            managed = bool(self.connections)
            if robot_id is None:
                connection = next(iter(self.connections.values())) if len(self.connections) == 1 else None
            else:
                connection = self.connections.get(robot_id)
        if managed and (robot_id is None or connection is not None):
            if connection is None or connection.relay_server is None:
                return None
            try:
                frame = connection.relay_server.config.app.state.runtime.snapshot().model_dump(mode="json")
                if (frame.get("robot_id"), frame.get("source_kind"), frame.get("upload", {}).get("stage")) == (
                    connection.identity["robot_id"], connection.identity["source_kind"], "upper_computer"
                ):
                    return frame
            except (HTTPException, AttributeError, ValueError):
                pass
            return None
        # A specific legacy robot may still use its existing receiver alongside managed peers.
        from .recordings import relay_frame

        frames = []
        for receiver_port in (18972, 8892):
            frame = relay_frame(f"http://127.0.0.1:{receiver_port}")
            if frame and (robot_id is None or frame.get("robot_id") == robot_id):
                if robot_id is not None:
                    return frame
                frames.append(frame)
        return frames[0] if len(frames) == 1 else None


def create_station_app(directory, port=DEFAULT_PORT, *, tunnel_factory=None):
    directory = prepare_state(directory)
    viewer = (directory / "viewer-token.txt").read_text().strip()
    control = (directory / "station-token.txt").read_text().strip()
    registry.add(viewer)
    registry.add(control)
    central_url = f"http://127.0.0.1:{port}"

    def reader(request: Request, authorization: Annotated[str | None, Header()] = None):
        supplied = (authorization or "").removeprefix("Bearer ")
        cookie = request.cookies.get("rp1_station_viewer", "")
        if not (hmac.compare_digest(supplied, viewer) or hmac.compare_digest(cookie, viewer)):
            raise HTTPException(401, "需要本机快捷连接凭据")

    database_file = directory / "postgres-url.txt"
    database_url = f"sqlite:///{directory / 'monitor.sqlite'}"
    if database_file.exists():
        if database_file.is_symlink() or database_file.stat().st_mode & 0o077:
            raise ValueError("PostgreSQL连接文件必须为0600私有普通文件")
        database_url = database_file.read_text().strip().replace("postgresql://", "postgresql+psycopg://", 1)
        if not database_url.startswith(("postgresql://", "postgresql+psycopg://")):
            raise ValueError("长期历史库只接受PostgreSQL连接")
    add_database_secret(database_url)
    from .fleet_recordings import FleetRecorder
    from .recording_api import register_recordings

    app = create_app(BackendSettings(
        database_url=database_url, initialize=not database_file.exists(),
        device_config=directory / "devices.json", viewer_token=viewer, database_managed=True,
    ), read_dependency=reader)
    from .station_logs import register_logs

    register_logs(app, reader, viewer, port)
    manager = StationManager(directory, central_url, app.state.store, tunnel_factory)
    app.state.station = manager
    recording_source = manager.recording_source

    def record_control(request: Request):
        if not hmac.compare_digest(request.headers.get("x-rp1-station-token", ""), control):
            raise HTTPException(403, "需要本机监控记录操作凭据")

    def recording_roster():
        return [{**row["robot"], "connected": row["connected"]}
                for row in manager.status()["connections"]]

    recorder = FleetRecorder(app.state.store, directory, recording_source, recording_roster)
    manager.recorder = recorder
    app.state.recorder = recorder
    register_recordings(app, recorder, recording_source, reader, record_control)

    @app.get("/api/v1/station/busy", dependencies=[Depends(reader)])
    def maintenance_busy():
        with manager.state_lock:
            return {"connections": [{"robot_id": robot_id, "busy": connection.deploy_lock.locked()}
                                    for robot_id, connection in manager.connections.items()]}

    @app.get("/api/v1/station/display-presence", dependencies=[Depends(reader)])
    def display_presence():
        from .display_presence import MAX_ROBOTS, active_run, observation

        roster = [item for item in recording_roster() if item.get("source_kind") == "ros2"]
        roster = sorted(roster, key=lambda item: not item["connected"])[:MAX_ROBOTS]
        sessions = recorder.display_sessions([item["robot_id"] for item in roster])
        rows = []
        for item in roster:
            robot_id = item["robot_id"]
            online = item["connected"] and manager.display_connected(robot_id)
            row = observation(item, online=online)
            if row is not None:
                if online and (run := active_run(sessions.get(robot_id), robot_id)):
                    row["run"] = run
                rows.append(row)
        return {"robots": rows}

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with original_lifespan(application):
            recorder.start_thread()
            try:
                yield
            finally:
                try:
                    recorder.close()
                finally:
                    manager.close()

    app.router.lifespan_context = lifespan

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse(status_code=422, content={"detail": "参数无效，请核对地址、编号、时间范围、保存指标和频率"})

    @app.middleware("http")
    async def station_origin(request, call_next):
        if request.headers.get("host") != f"127.0.0.1:{port}":
            return JSONResponse(status_code=403, content={"detail": "只允许本机快捷连接地址"})
        if request.url.path.startswith("/api/v1/station"):
            origin = request.headers.get("origin")
            if origin not in (None, central_url):
                return JSONResponse(status_code=403, content={"detail": "只允许本机同源连接"})
            if request.method != "GET" and origin is not None:
                return JSONResponse(status_code=403, content={"detail": "网页仅展示数据，连接和采集操作请使用原生上位机"})
            if request.method != "GET" and not hmac.compare_digest(
                request.headers.get("x-rp1-station-token", ""), control
            ):
                return JSONResponse(status_code=403, content={"detail": "连接请求未通过本机校验"})
        response = await call_next(request)
        workspace_page = getattr(request.scope.get("route"), "name", "") == "robot_workspace"
        if (request.method == "GET" and response.status_code == 200
                and (request.url.path in ("/recordings", "/robots", "/") or workspace_page)):
            response.set_cookie("rp1_station_viewer", viewer, httponly=True, samesite="strict")
        if request.url.path.startswith(("/connect", "/recordings", "/api/v1/station")):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/connect", include_in_schema=False)
    def connect_page():
        response = RedirectResponse("/robots", status_code=307)
        response.set_cookie("rp1_station_viewer", viewer, httponly=True, samesite="strict")
        return response

    @app.get("/api/v1/station", dependencies=[Depends(reader)])
    def state(robot_id: RobotId | None = None):
        return {**manager.status(robot_id), "recording": recorder.state(robot_id), "app_version": __version__}

    def failure(action, code, status, message, robot_id=""):
        incident = new_incident()
        logging.getLogger("rp1.station").log(
            logging.ERROR if status >= 500 else logging.WARNING,
            f"station.{action}_failed", exc_info=True,
            extra={"code": code, "incident": incident, "robot_id": robot_id or ""},
        )
        return HTTPException(status, f"{scrub(message)}（诊断编号 {incident}）")

    @app.post("/api/v1/station/connect", dependencies=[Depends(reader)])
    def connect_robot(query: ConnectRequest):
        with registry.using(query.password.get_secret_value()):
            try:
                return manager.connect(query)
            except HostKeyRequired as exc:
                return {"status": "host_key_required", "host": exc.host, "fingerprint": exc.fingerprint}
            except HostKeyChanged as exc:
                return {"status": "host_key_changed", "host": exc.host, "fingerprint": exc.fingerprint,
                        "previous_fingerprint": exc.previous, "robot_id": exc.robot_id or query.expected_robot_id,
                        "authenticated": exc.robot_id is not None}
            except ValueError as exc:
                raise failure("connect_robot", "E-STATION-CONNECT", 422, str(exc), query.expected_robot_id) from None
            except Exception:
                raise failure("connect_robot", "E-STATION-CONNECT", 503, "连接暂不可用，请检查电脑后台状态后重试", query.expected_robot_id) from None

    @app.post("/api/v1/station/disconnect", dependencies=[Depends(reader)])
    def disconnect_robot(query: DisconnectRequest | None = None):
        robot_id = query.robot_id if query else None
        try:
            manager.disconnect(robot_id)
        except ValueError as exc:
            raise failure("disconnect_robot", "E-STATION-DISCONNECT", 422, str(exc), robot_id) from None
        return manager.status(robot_id)

    @app.post("/api/v1/station/hand-inventory", dependencies=[Depends(reader)])
    def hand_inventory(query: NativeRobotRequest):
        from .hand_inventory import read
        try:
            return read(manager,query)
        except Exception:
            raise failure("hand_inventory","E-HAND-PROBE",409,"未取得可靠的灵巧手身份，未启动动作",query.robot_id) from None

    @app.post("/api/v1/station/observer-maintenance", dependencies=[Depends(reader)])
    def update_observer(query: ObserverUpdateRequest):
        from .observer_update import install

        try:
            return install(manager, query)
        except ValueError as exc:
            raise failure("observer_update", "E-OBSERVER-UPDATE", 409, str(exc), query.robot_id) from None
        except Exception:
            raise failure("observer_update", "E-OBSERVER-UPDATE", 503,
                          "SSH 或采集端暂不可用，等待自动复查", query.robot_id) from None

    @app.post("/api/v1/station/factory-latest", dependencies=[Depends(reader)])
    def factory_latest(query: FactoryLatestRequest, request: Request):
        try:
            return manager.factory_latest(query, include_version=request.headers.get("x-rp1-observer-version") == "1")
        except ValueError as error:
            raise failure("factory_latest", "E-FACTORY-LATEST", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("factory_latest", "E-FACTORY-LATEST", 503,
                          "机器人测试结果同步回执未确认，请重新读取", query.robot_id) from None

    @app.post("/api/v1/station/wifi-image", dependencies=[Depends(reader)])
    def wifi_image(query: WifiImageRequest):
        try:
            return manager.wifi_image(query)
        except ValueError as error:
            raise failure("wifi_image", "E-WIFI-IMAGE", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("wifi_image", "E-WIFI-IMAGE", 503, "无法核验镜像，请检查网线和采集端", query.robot_id) from None

    @app.post("/api/v1/station/wifi-inventory", dependencies=[Depends(reader)])
    def wifi_inventory(query: WifiInventoryRequest):
        try:
            return manager.wifi_inventory(query)
        except ValueError as error:
            raise failure("wifi_inventory", "E-WIFI-READ", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("wifi_inventory", "E-WIFI-READ", 503, "读取无线网卡失败，请检查网线连接", query.robot_id) from None

    @app.post("/api/v1/station/head-main-versions", dependencies=[Depends(reader)])
    def head_main_versions(query: NativeRobotRequest):
        try:
            return manager.head_main_read(query)
        except ValueError as error:
            raise failure("head_main_versions", "E-HEAD-READ", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("head_main_versions", "E-HEAD-READ", 503, "主控软件包查询失败", query.robot_id) from None

    @app.post("/api/v1/station/head-main-joy", dependencies=[Depends(reader)])
    def head_main_joy(query: NativeRobotRequest):
        try:
            return _JoyStream(manager.head_main_joy(query))
        except ValueError as error:
            raise failure("head_main_joy", "E-HEAD-JOY", 409, str(error), query.robot_id) from None

    @app.post("/api/v1/station/head-main-pings", dependencies=[Depends(reader)])
    def head_main_pings(query: NativeRobotRequest):
        try:
            return manager.head_main_read(query, pings=True)
        except ValueError as error:
            raise failure("head_main_pings", "E-HEAD-PING", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("head_main_pings", "E-HEAD-PING", 503, "主控互通测试中断", query.robot_id) from None

    @app.post("/api/v1/station/deploy-revision", dependencies=[Depends(reader)])
    def deploy_revision(query: NativeRobotRequest):
        try:
            return manager.deploy_revision(query)
        except ValueError as error:
            raise failure("deploy_revision", "E-DEPLOY-READ", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("deploy_revision", "E-DEPLOY-READ", 503, "读取部署版本失败，请检查机器人连接", query.robot_id) from None

    @app.post("/api/v1/station/deploy-revision/captures", dependencies=[Depends(reader)])
    def capture_deployment(query: DeploymentCaptureRequest):
        try:
            return manager.deploy_revision(query)
        except ValueError as error:
            raise failure("capture_deployment", "E-DEPLOY-SAVE", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("capture_deployment", "E-DEPLOY-SAVE", 503, "机器人保存回执未确认，请重连后核对", query.robot_id) from None

    @app.post("/api/v1/station/factory-ledger", dependencies=[Depends(reader)])
    def factory_ledger(query: FactoryLedgerRequest):
        try:
            return manager.factory_ledger(query)
        except ValueError as error:
            raise failure("factory_ledger", "E-FACTORY-LEDGER", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("factory_ledger", "E-FACTORY-LEDGER", 503,
                          "机器人测试档案回执未确认，请重新读取", query.robot_id) from None

    @app.post("/api/v1/station/mtbf-journal", dependencies=[Depends(reader)])
    def mtbf_journal(query: MtbfJournalRequest):
        try:
            return manager.mtbf_journal(query)
        except ValueError as error:
            raise failure("mtbf_journal", "E-MTBF-JOURNAL", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("mtbf_journal", "E-MTBF-JOURNAL", 503,
                          "机器人MTBF运行日志回执未确认，请重新同步", query.robot_id) from None

    @app.post("/api/v1/station/mtbf-runs", dependencies=[Depends(reader)])
    def mtbf_runs(query: MtbfRunRequest):
        from .factory_client import FactoryClientError

        try:
            return manager.mtbf_runs(query)
        except FactoryClientError as error:
            raise failure("mtbf_runs", "E-MTBF-RUN", error.status_code if error.status_code < 500 else 503,
                          str(error), query.robot_id) from None
        except ValueError as error:
            raise failure("mtbf_runs", "E-MTBF-RUN", 409, str(error), query.robot_id) from None
        except Exception:
            raise failure("mtbf_runs", "E-MTBF-RUN", 503,
                          "机器人MTBF运行段回执未确认，请同步后核对当前运行段", query.robot_id) from None

    @app.get("/api/v1/station/deploy-connection", dependencies=[Depends(reader)])
    def deploy_connection(robot_id: RobotId, relay_url: str):
        try:
            return manager.deploy_connection(robot_id, relay_url)
        except ValueError as error:
            raise failure("deploy_connection", "E-STATION-BIND", 409, str(error), robot_id) from None

    @app.post("/api/v1/station/motor-parameters", dependencies=[Depends(reader)])
    def motor_parameters(query: MotorParameterRequest):
        with registry.using(query.sudo_password.get_secret_value() if query.sudo_password else None):
            try:
                return manager.motor_parameters(query)
            except (ValueError, OSError) as error:
                raise failure("motor_parameters", "E-MAINT-PARAM", 409, str(error), query.robot_id) from None
            except Exception:
                raise failure("motor_parameters", "E-MAINT-PARAM", 503, "参数操作回执未确认，请重新读取实际值；不会自动重复写入", query.robot_id) from None

    @app.post("/api/v1/station/motor-firmware", dependencies=[Depends(reader)])
    def motor_firmware(query: MotorFirmwareRequest):
        with registry.using(query.sudo_password.get_secret_value() if query.sudo_password else None):
            try:
                return manager.motor_firmware(query)
            except (ValueError, OSError) as error:
                raise failure("motor_firmware", "E-MAINT-FW", 409, str(error), query.robot_id) from None
            except Exception:
                raise failure("motor_firmware", "E-MAINT-FW", 503, "固件操作回执未确认，请现场核对电机版本后再决定下一步", query.robot_id) from None

    @app.post("/api/v1/station/light-test", dependencies=[Depends(reader)])
    def light_test(query: LightTestRequest):
        with registry.using(query.sudo_password.get_secret_value() if query.sudo_password else None):
            try:
                return manager.light_test(query)
            except ValueError as error:
                raise failure("light_test", "E-MAINT-LIGHT", 409, str(error), query.robot_id) from None
            except Exception:
                raise failure("light_test", "E-MAINT-LIGHT", 503, "未收到点灯回执，请核对机器人连接后再试", query.robot_id) from None

    @app.post("/api/v1/station/bms-recovery", dependencies=[Depends(reader)])
    def bms_recovery(query: BmsRecoveryRequest):
        with registry.using(query.sudo_password.get_secret_value() if query.sudo_password else None):
            try:
                return manager.bms_recovery(query)
            except ValueError as error:
                raise failure("bms_recovery", "E-MAINT-BMS", 409, str(error), query.robot_id) from None
            except Exception:
                raise failure("bms_recovery", "E-MAINT-BMS", 503, "BMS重启回执未确认，请先读取状态，勿直接重复重启。", query.robot_id) from None

    @app.post("/api/v1/station/deploy-launches", dependencies=[Depends(reader)])
    def deploy_launch_disabled():
        raise HTTPException(410, "上位机策略启动已移除，请到机器人端手动启动deploy；本页仅记录和读取测试数据")

    return app


def run_station(directory, port):
    import uvicorn

    directory = prepare_state(directory)
    with (directory / "station.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("该快捷连接后台已运行，请勿重复启动") from None
        configure("station", directory / "logs")
        uvicorn.run(create_station_app(directory, port), host="127.0.0.1", port=port, access_log=False)


def rotate_startup_log(path, limit=20 * 1024 * 1024, backups=5):
    if path.exists() and path.stat().st_size >= limit:
        for index in range(backups, 0, -1):
            source = path if index == 1 else path.with_suffix(f".log.{index - 1}")
            if source.exists():
                source.replace(path.with_suffix(f".log.{index}"))


def _station_lock_owner(directory):
    lock = (directory / "station.lock").stat()
    target = (os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino)
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"]:
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == target:
                return int(fields[4])
    return None


def _replace_idle_station(directory, port, probe):
    """Graceful exit only for our own idle, lock-holding station, including pre-version builds."""
    from .software_update import release_version
    from .update_commands import station_idle
    from .workbench_activity import legacy_desktop_is_open

    pid = _station_lock_owner(directory)
    if not pid or pid <= 1:
        return False
    process = Path("/proc") / str(pid)
    handle = os.pidfd_open(pid)
    try:
        args = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        expected = [b"-m", b"rp1_monitor", b"station", b"--state-dir", os.fsencode(directory),
                    b"--port", str(port).encode()]
        interpreter = os.fsencode(sys.executable)
        if (process.stat().st_uid != os.getuid() or not (process / "exe").samefile(sys.executable)
                or args not in ([interpreter, *expected], [interpreter, b"-I", *expected])
                or _station_lock_owner(directory) != pid or legacy_desktop_is_open()):
            return False
        state = probe()
        if not state or not station_idle(state):
            return False
        version = state.get("app_version")
        if version is not None and release_version(version) >= release_version(__version__):
            return False
        if _station_lock_owner(directory) != pid:
            return False
        signal.pidfd_send_signal(handle, signal.SIGTERM)
        return bool(io_select.select([handle], [], [], 8)[0])
    finally:
        os.close(handle)


def ensure_station(directory, port=DEFAULT_PORT):
    directory = prepare_state(directory)
    url = f"http://127.0.0.1:{port}"
    viewer = (directory / "viewer-token.txt").read_text().strip()

    def probe():
        try:
            with httpx.Client(timeout=0.5, trust_env=False) as client:
                response = client.get(url + "/api/v1/station", headers={"Authorization": f"Bearer {viewer}"})
                if response.status_code != 200:
                    raise ValueError("快捷连接端口被其他服务占用，请指定空闲端口")
                state = response.json()
                if state.get("mode") != "local_station":
                    raise ValueError("快捷连接端口未返回本机工位状态")
                return state
        except (httpx.ConnectError, httpx.TimeoutException):
            return None

    state = probe()
    if state:
        if state.get("app_version") == __version__:
            return url, directory / "viewer-token.txt"
        from .update_commands import station_idle

        # Preserve live sessions and their disconnect controls. The desktop shows the mismatch.
        if not station_idle(state) or not _replace_idle_station(directory, port, probe):
            logging.getLogger("rp1.station").warning("station.upgrade_pending")
            return url, directory / "viewer-token.txt"
    rotate_startup_log(directory / "station.log")
    with (directory / "station.log").open("ab") as log:
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "rp1_monitor", "station", "--state-dir", str(directory), "--port", str(port)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, env=env,
            cwd=directory,
        )
    for _ in range(60):
        if (state := probe()) and state.get("app_version") == __version__:
            return url, directory / "viewer-token.txt"
        if process.poll() is not None:
            raise ValueError("快捷连接后台启动失败，请查看专用目录station.log")
        time.sleep(0.1)
    raise ValueError("快捷连接后台尚未就绪，请查看station.log后重试")
