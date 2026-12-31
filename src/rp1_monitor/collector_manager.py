"""Native-PC SSH management for the robot-only read-only collector."""

import base64
import hashlib
import json
import socket
import stat
import time
import uuid
import zlib
from contextlib import closing
from pathlib import Path, PurePosixPath

from .ssh_transport import PendingHostKeys, check_host_key, parse_ssh_target

ACTIONS = {"status", "install", "update", "start", "stop", "uninstall", "set_sample_sn"}
MAX_BUNDLE_BYTES = 128 * 1024 * 1024
_UNREAD = object()


def default_bundle_path():
    path = Path(__file__).with_name("data") / "collector-bundle.zip"
    return path if path.is_file() else None


# Reviewed standard-library helpers that a runtime action imports as ``rp1_monitor.<name>``.
RUNTIME_HELPERS = {"maintenance-probe": ("collector_maintenance",),
                   "maintenance-apply": ("collector_maintenance",),
                   "mtbf-boot": ("mtbf_boot",), "capture-deployment": ("deploy_revision",), "mtbf-journal": ("mtbf_events",),
                   "status": ("image_environment",), "factory-ledger": ("wifi_archive",)}


def _runtime_command(*, deployment=False, helpers=()):
    source = Path(__file__).with_name("collector_runtime.py").read_bytes()
    encoded = base64.b64encode(zlib.compress(source)).decode("ascii")
    modules = ""
    names = (("deploy_revision",) if deployment else ()) + tuple(helpers)
    if names:
        modules = ("import types\n"
                   "pkg=types.ModuleType('rp1_monitor'); pkg.__path__=[]; sys.modules[pkg.__name__]=pkg\n")
    for name in names:
        helper = base64.b64encode(zlib.compress(Path(__file__).with_name(name + ".py").read_bytes())).decode("ascii")
        tag = name.replace("_", "-")
        modules += (
            f"mod=types.ModuleType('rp1_monitor.{name}'); sys.modules[mod.__name__]=mod\n"
            f"exec(compile(zlib.decompress(base64.b64decode('{helper}')),'<rp1-{tag}>','exec'),mod.__dict__)\n"
        )
    # Only the constant reviewed helper is shell-quoted; requests use stdin JSON.
    code = (
        "import base64,json,sys,types,zlib\nrt=types.ModuleType('rp1_monitor.collector_runtime'); sys.modules[rt.__name__]=rt\nnamespace=rt.__dict__; namespace['__package__']='rp1_monitor'\n"
        f"{modules}exec(compile(zlib.decompress(base64.b64decode('{encoded}')),'<rp1-collector-manager>','exec'),namespace)\n"
        "try:\n"
        " request=json.loads(sys.stdin.read())\n result=namespace['main'](request)\n"
        "except Exception as error:\n result={'ok':False,'error':str(error)}\n"
        "print(json.dumps(result,ensure_ascii=False,separators=(',',':')))\n"
    )
    import shlex

    return "python3 -I -B -c " + shlex.quote(code)


class CollectorManager:
    """No credentials are persisted; no control of deploy, TUI or motors."""

    def __init__(self, target, password, known_hosts, *, confirmed_fingerprint="", previous_fingerprint=""):
        self.username, self.host = parse_ssh_target(target)
        self.password = password
        self.known_hosts = Path(known_hosts)
        self.confirmed_fingerprint = confirmed_fingerprint
        self.previous_fingerprint = previous_fingerprint
        self.transport = None

    def _connect(self, key_file=None):
        if self.transport is not None and self.transport.is_active():
            return
        import paramiko

        connection = None
        try:
            connection = socket.create_connection((self.host, 22), timeout=8)
            transport = paramiko.Transport(connection)
            self.transport = transport
            transport.auth_timeout = 10
            transport.start_client(timeout=8)
            keys = paramiko.HostKeys()
            key_file = key_file or self.known_hosts
            if key_file.is_file():
                keys.load(str(key_file))
            changed = check_host_key(
                keys, self.host, transport.get_remote_server_key(), self.confirmed_fingerprint,
                previous=self.previous_fingerprint,
            )
            try:
                transport.auth_password(self.username, self.password, fallback=True)
            except paramiko.BadAuthenticationType:
                raise ValueError("机器人未允许当前 SSH 密码登录方式；尚未执行采集端操作。请核对机器人 SSH 登录设置") from None
            except paramiko.AuthenticationException:
                raise ValueError("SSH 登录认证失败：机器人未接受本次用户名或密码。请重新输入 SSH 密码后刷新状态；尚未执行采集端操作") from None
            if not transport.is_authenticated():
                raise ValueError("SSH认证失败")
            if changed:
                key_file.parent.mkdir(parents=True, exist_ok=True)
                keys.save(str(key_file))
                key_file.chmod(0o600)
            transport.set_keepalive(10)
        except Exception:
            if self.transport is not None:
                self.transport.close()
                self.transport = None
            if connection is not None:
                connection.close()
            raise

    def _upload(self, bundle, robot_id):
        import paramiko

        path = Path(bundle)
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= MAX_BUNDLE_BYTES:
            raise ValueError("请选择128MiB以内的采集端离线ZIP安装包")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        bundle_id = uuid.uuid4().hex
        with paramiko.SFTPClient.from_transport(self.transport) as sftp:
            sftp.get_channel().settimeout(20)
            deadline = time.monotonic() + 75
            home = PurePosixPath(sftp.normalize("."))
            if not home.is_absolute() or str(home) == "/":
                raise ValueError("无法确认机器人普通用户主目录")
            parent = home
            for name in (".cache", "rp1-collector-upload"):
                parent /= name
                try:
                    mode = sftp.lstat(str(parent)).st_mode
                except FileNotFoundError:
                    sftp.mkdir(str(parent), mode=0o700)
                    mode = sftp.lstat(str(parent)).st_mode
                if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
                    raise ValueError("机器人上传缓存路径不是独立目录")
            marker = str(parent / ".rp1-collector-owner.json")
            entries = sftp.listdir(str(parent))
            if not entries:
                with sftp.file(marker, "wx") as output:
                    output.write(json.dumps({"schema": 1, "product": "rp1-monitor-robot",
                                             "robot_id": robot_id}).encode("utf-8"))
                sftp.chmod(marker, 0o600)
            elif ".rp1-collector-owner.json" in entries:
                if not stat.S_ISREG(sftp.lstat(marker).st_mode):
                    raise ValueError("机器人上传缓存标记不是普通文件")
                with sftp.file(marker, "rb") as source:
                    owner = json.loads(source.read(16384))
                if (owner.get("schema") != 1 or owner.get("product") != "rp1-monitor-robot"
                        or owner.get("robot_id") != robot_id):
                    raise ValueError("上传缓存绑定的机器人编号不一致，请刷新状态核对")
            else:
                raise ValueError("上传缓存缺少归属标记")
            remote = str(parent / (bundle_id + ".zip"))
            # Exclusive creation prevents accidental replacement of any remote file.
            with sftp.file(remote, "wx") as output, path.open("rb") as source:
                sftp.chmod(remote, 0o600)
                while data := source.read(1024 * 1024):
                    if time.monotonic() >= deadline:
                        raise ValueError("离线包上传超时，未发出安装请求")
                    output.write(data)
        return {"bundle_id": bundle_id, "bundle_sha256": digest}

    @staticmethod
    def request_over_ssh(transport, request):
        archive = request["action"] in {"factory-latest", "factory-ledger", "mtbf-journal"}
        limit = (9 if archive else 2) * 1024**2
        reply_limit = 18 * 1024**2 if request["action"] == "factory-ledger" else limit
        if request.get("op") in ("review_sn", "correct_sn"):
            reply_limit = 48 * 1024**2
        body = json.dumps(request, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if len(body) > limit:
            raise ValueError("采集端管理请求超过上限")
        channel = transport.open_session(timeout=10)
        raw_out, raw_err = bytearray(), bytearray()
        try:
            capture = request["action"] == "capture-deployment"
            channel.settimeout(15)
            helpers = RUNTIME_HELPERS.get(request["action"], ())
            if request["action"] == "factory-ledger":
                if request.get("op") == "interactive_head":
                    helpers = ("head_gamepad", "head_checks", "head_archive")
                if "identity_proof" in request:
                    helpers += ("collector_maintenance",)
            channel.exec_command(_runtime_command(helpers=helpers))
            channel.sendall(body)
            channel.shutdown_write()
            timeout = 340 if request["action"] == "maintenance-apply" else 240 if request["action"] in {"install", "update"} else 45
            deadline = time.monotonic() + (150 if capture else timeout)
            while True:
                if channel.recv_ready():
                    raw_out.extend(channel.recv(65536))
                if channel.recv_stderr_ready():
                    raw_err.extend(channel.recv_stderr(65536))
                # Ledger replies can include both the event archive and its latest-row view.
                if len(raw_out) + len(raw_err) > reply_limit:
                    raise ValueError("采集端管理响应超过上限，请检查机器人安装日志")
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if time.monotonic() > deadline:
                    raise ValueError("SSH操作超时，机器人最终状态未知；请刷新状态后再操作")
                time.sleep(0.02)
            code = channel.recv_exit_status()
            import logging

            from .logging_setup import scrub

            detail = scrub(raw_err.decode("utf-8", errors="replace")).strip()[-1600:]
            if detail:
                logging.getLogger("rp1.collector").warning("collector.remote_stderr", extra={"detail": detail})
            if code:
                raise ValueError("采集端操作未完成：" + (detail or f"远程退出码{code}"))
            try:
                result = json.loads(raw_out)
            except (ValueError, UnicodeDecodeError) as error:
                raise ValueError("机器人未返回有效管理结果，请刷新状态") from error
            if not isinstance(result, dict):
                raise ValueError("采集端管理响应格式错误")
            if result.get("ok") is False or result.get("error"):
                raise ValueError(str(result.get("error") or result.get("message") or "操作失败"))
            return result
        finally:
            channel.close()

    def _request(self, request):
        return self.request_over_ssh(self.transport, request)

    def run(self, action, bundle_path=None, robot_id="", confirm_delete=False, *,
            sample_sn=None, expected_sample_sn=_UNREAD):
        if action not in ACTIONS:
            raise ValueError("不支持的采集端操作")
        if action == "uninstall" and confirm_delete is not True:
            raise ValueError("卸载需确认删除机器人内本工具的全部数据")
        request = {"action": action}
        # Discovery must work even when the operator entered a different sample SN.
        if robot_id and action != "status":
            request["robot_id"] = robot_id
        if action == "uninstall":
            request["confirm_delete"] = True
        if action in {"install", "set_sample_sn"}:
            from .factory_store import _sn

            request["sample_sn"] = _sn(sample_sn)
        elif sample_sn is not None:
            raise ValueError("修改样品 SN 请使用单独的登记操作")
        if action == "set_sample_sn":
            if expected_sample_sn is _UNREAD or not robot_id:
                raise ValueError("登记样品 SN 前请刷新状态并核对机器人编号")
            request["expected_sample_sn"] = expected_sample_sn
        bundle = None
        if action in {"install", "update"}:
            bundle = Path(bundle_path) if bundle_path else default_bundle_path()
            if bundle is None or not bundle.is_file():
                raise ValueError("当前上位机缺少采集端离线安装包，请选择collector-bundle.zip")
            if not robot_id.strip():
                raise ValueError("安装或更新前请填写机器人编号")
        from .logging_setup import registry

        with registry.using(self.password):
            if self.previous_fingerprint:
                if action != "status" or self.known_hosts.name != "known_hosts":
                    raise ValueError("请先在未绑定机器人的管理窗口刷新状态并核对新指纹")
                with closing(PendingHostKeys(self.known_hosts.parent)) as pending:
                    self._connect(pending.stage(self.known_hosts))
                    result = self._request(request)
                    if (type(result.get("installed")) is not bool
                            or (result["installed"] and not result.get("robot_id"))
                            or (robot_id and result.get("robot_id") not in (None, robot_id))):
                        raise ValueError("采集端身份与填写的编号不一致或状态无效，未更新指纹")
                    pending.commit()
                    return result
            self._connect()
            if bundle is not None:
                request.update(self._upload(bundle, robot_id))
            return self._request(request)

    def close(self):
        if self.transport is not None:
            self.transport.close()
            self.transport = None
        self.password = ""
