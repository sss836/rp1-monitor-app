"""Password SSH forwarding on the PC. Never opens a shell or executes robot commands."""

import base64
import fcntl
import hashlib
import hmac
import os
import re
import select
import shlex
import socket
import socketserver
import tempfile
import threading
from pathlib import Path


def parse_ssh_target(value):
    parts = shlex.split(value.strip())
    if len(parts) == 2 and parts[0] == "ssh":
        parts = parts[1:]
    if len(parts) != 1 or not re.fullmatch(
        r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}@[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", parts[0]
    ):
        raise ValueError("SSH地址应为 ssh 用户名@IP 或 用户名@IP，不包含其他命令或参数")
    return parts[0].split("@", 1)


def station_host_file(directory, robot_id=None):
    if not robot_id:
        return Path(directory) / "known_hosts"
    digest = hashlib.sha256(robot_id.encode("utf-8")).hexdigest()
    return Path(directory) / ("known_hosts-" + digest)


def fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class HostKeyRequired(ValueError):
    def __init__(self, host, value):
        super().__init__("首次连接，请核对机器人主机指纹后确认")
        self.host, self.fingerprint = host, value


class HostKeyChanged(ValueError):
    def __init__(self, host, previous, observed):
        super().__init__("机器人主机指纹已改变，请核对设备身份和新指纹")
        self.host, self.previous, self.fingerprint = host, previous, observed
        self.robot_id = None


def check_host_key(host_keys, host, key, confirmed, *, previous=""):
    observed = fingerprint(key)
    known = host_keys.lookup(host)
    if previous and (confirmed != observed or not known or len(known) != 1
                     or fingerprint(next(iter(known.values()))) != previous):
        raise ValueError("确认期间主机指纹已变化，请重新连接并核对")
    if known and host_keys.check(host, key):
        return False
    if known:
        if len(known) != 1 or host not in host_keys.keys():
            raise ValueError("主机指纹记录存在多个密钥或使用了散列地址，无法自动替换，请核对")
        old = next(iter(known.values()))
        if not previous:
            raise HostKeyChanged(host, fingerprint(old), observed)
        # Paramiko removes a whole line, which can contain other host aliases.
        aliases = [name for name in host_keys.keys() if name != host and host_keys.check(name, old)]
        del host_keys[host]
        for name in aliases:
            if not host_keys.check(name, old):
                host_keys.add(name, old.get_name(), old)
    elif not confirmed or not hmac.compare_digest(confirmed, observed):
        raise HostKeyRequired(host, observed)
    host_keys.add(host, key.get_name(), key)
    return True


class PendingHostKeys:
    """Stage private station pins and publish only after their consumer verifies the peer."""

    def __init__(self, directory):
        self.temp = tempfile.TemporaryDirectory(dir=directory)
        self.originals = {}

    def stage(self, path):
        if path.is_symlink():
            raise ValueError("主机指纹文件不能是符号链接")
        original = path.read_bytes() if path.exists() else None
        self.originals[path] = original
        staged = Path(self.temp.name) / path.name
        if original is not None:
            staged.write_bytes(original)
        return staged

    def commit(self):
        # Native collector management and the station can run in separate processes.
        directory = os.open(Path(self.temp.name).parent, os.O_DIRECTORY)
        written = []
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            for path, original in self.originals.items():
                if path.is_symlink() or (path.read_bytes() if path.exists() else None) != original:
                    raise ValueError("连接期间主机指纹记录已更新，请重新连接并核对")
            for path, original in self.originals.items():
                staged = Path(self.temp.name) / path.name
                if staged.exists() and staged.read_bytes() != original:
                    staged.chmod(0o600)
                    staged.replace(path)
                    written.append(path)
        except OSError:
            for path in written:
                if self.originals[path] is None:
                    path.unlink()
                else:
                    backup = Path(self.temp.name) / path.name
                    backup.write_bytes(self.originals[path])
                    backup.chmod(0o600)
                    backup.replace(path)
            raise
        finally:
            os.close(directory)

    def close(self):
        self.temp.cleanup()


class _ForwardServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        # Expected disconnects must not print request data or authentication context.
        pass


class SshTunnel:
    def __init__(self, transport, remote_port):
        self.transport = transport
        self.remote_port = remote_port
        tunnel = self

        class Forward(socketserver.BaseRequestHandler):
            def handle(self):
                channel = None
                try:
                    channel = tunnel.transport.open_channel(
                        "direct-tcpip", ("127.0.0.1", tunnel.remote_port), self.client_address,
                        timeout=5,
                    )
                    if channel is None:
                        return
                    self.request.settimeout(5)
                    channel.settimeout(5)
                    while tunnel.transport.is_active():
                        ready, _, _ = select.select([self.request, channel], [], [], 1)
                        if self.request in ready:
                            data = self.request.recv(65536)
                            if not data:
                                break
                            channel.sendall(data)
                        if channel in ready:
                            data = channel.recv(65536)
                            if not data:
                                break
                            self.request.sendall(data)
                except (OSError, EOFError):
                    pass
                finally:
                    if channel is not None:
                        channel.close()

        self.server = _ForwardServer(("127.0.0.1", 0), Forward)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @classmethod
    def connect(cls, target, password, known_hosts: Path, *, ssh_port=22,
                collector_port=8891, confirmed_fingerprint="", previous_fingerprint="", required_key=""):
        import paramiko

        username, host = parse_ssh_target(target)
        address = host if ssh_port == 22 else f"[{host}]:{ssh_port}"
        transport = None
        sock = None
        try:
            sock = socket.create_connection((host, ssh_port), timeout=5)
            transport = paramiko.Transport(sock)
            transport.auth_timeout = 10
            transport.banner_timeout = 5
            transport.start_client(timeout=8)
            key = transport.get_remote_server_key()
            if required_key and not hmac.compare_digest(fingerprint(key), required_key):
                raise ValueError("重连主机指纹变化，未发送密码")
            keys = paramiko.HostKeys()
            if known_hosts.exists():
                keys.load(str(known_hosts))
            changed = check_host_key(keys, address, key, confirmed_fingerprint, previous=previous_fingerprint)
            # Password authentication is attempted only after host verification.
            transport.auth_password(username, password, fallback=True)
            if not transport.is_authenticated():
                raise ValueError("SSH认证未完成")
            if changed:
                keys.save(str(known_hosts))
                known_hosts.chmod(0o600)
            transport.set_keepalive(15)
            return cls(transport, collector_port)
        except (HostKeyRequired, ValueError):
            if transport:
                transport.close()
            if sock:
                sock.close()
            raise
        except paramiko.AuthenticationException:
            if transport:
                transport.close()
            if sock:
                sock.close()
            raise ValueError("SSH用户名或密码不正确，或机器人未允许密码登录") from None
        except (OSError, EOFError, paramiko.SSHException):
            if transport:
                transport.close()
            if sock:
                sock.close()
            raise ValueError("SSH 连接失败，请检查网线或 Wi-Fi、机器人 IP、SSH 端口和服务") from None

    def close(self):
        self.transport.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
