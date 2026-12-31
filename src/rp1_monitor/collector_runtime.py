"""Ordinary-user lifecycle manager, transported over SSH and executed in memory.

Only the marked collector directory belongs to this manager. No motor, deploy,
TUI installation, system service or privileged command is performed here.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import venv
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

PRODUCT = "rp1-monitor-robot"
MANAGED = ".local/share/rp1-collector-managed"
UPLOAD = ".cache/rp1-collector-upload"
MARKER = ".rp1-collector-owner.json"
MAX_BUNDLE = 256 * 1024**2
CONFIG_KEYS = {"robot_id", "ros_setup", "dds_profile", "rmw_implementation",
               "fastdds_xml", "ros_domain_id", "tui_executor"}
SCRIPTS = {"scripts/start-robot.sh", "scripts/start-robot-background.sh",
           "scripts/observer-fastdds-profile.xml", "scripts/calibration_runtime.py",
           "scripts/calibration_preflight.py", "scripts/update_deploy.sh"}


def _json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024**2:
        raise ValueError("采集端元信息缺失、不安全或过大")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("采集端元信息必须是对象")
    return value


def _write(path, value):
    if path.is_symlink():
        raise ValueError("采集端元信息不能是符号链接")
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _plain_parents(path, home):
    """Never follow a user-facing path through a symlink into another tree."""
    path.relative_to(home)
    for item in (path, *path.parents):
        if item == home:
            break
        if item.is_symlink():
            raise ValueError("采集端管理路径包含符号链接，拒绝操作")
    return path


def _owned(root):
    value = _json(root / MARKER)
    if value.get("product") != PRODUCT or value.get("schema") != 1:
        raise ValueError("目录没有本采集端的归属标记，拒绝操作")
    if root.stat().st_uid != os.getuid():
        raise ValueError("采集端目录不属于当前 SSH 用户")
    return value


def _current(root):
    info = _json(root / "installation.json")
    name = info.get("release")
    if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{32}", name):
        raise ValueError("当前采集端版本目录无效")
    release = _plain_parents(root / "releases" / name, root)
    if not release.is_dir():
        raise ValueError("当前采集端版本目录不存在")
    return info, release


def _process(root):
    token_path = root / "process.json"
    if not token_path.exists():
        return None
    token = _json(token_path)
    pid = token.get("pid")
    if type(pid) is not int or pid <= 1:
        raise ValueError("采集端 PID 记录无效")
    try:
        process = Path(f"/proc/{pid}")
        fields = (process / "stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z" or fields[19] != token.get("start_time"):
            return None
        if process.stat().st_uid != os.getuid():
            raise ValueError("采集端 PID 属于其他用户")
        _, release = _current(root)
        args = (process / "cmdline").read_bytes().split(b"\0")
        if not any(args):
            return None  # Linux clears cmdline while a process is exiting.
        allowed = {str(release / "start-observer.sh").encode(),
                   str(release / ".venv/bin/python").encode()}
        if not allowed.intersection(args) or Path(os.readlink(process / "cwd")) != release:
            raise ValueError("采集端 PID 与本安装不匹配，拒绝停止其他进程")
        return token
    except (FileNotFoundError, ProcessLookupError):
        return None


def _port_open():
    try:
        with socket.create_connection(("127.0.0.1", 8891), timeout=.4):
            return True
    except ConnectionRefusedError:
        return False


def _owns_listener(pid):
    listening = set()
    try:
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            for line in Path(table).read_text().splitlines()[1:]:
                fields = line.split()
                if (len(fields) >= 10 and fields[1].rsplit(":", 1)[-1] == "22BB"
                        and fields[3] == "0A"):
                    listening.add("socket:[" + fields[9] + "]")
        for descriptor in Path(f"/proc/{pid}/fd").iterdir():
            try:
                if os.readlink(descriptor) in listening:
                    return True
            except OSError:
                pass
    except OSError:
        pass
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _api(path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open("http://127.0.0.1:8891" + path, timeout=1) as response:
        raw = response.read(2 * 1024**2 + 1)
        if len(raw) > 2 * 1024**2 or response.status != 200:
            raise ValueError("采集端接口返回无效")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("采集端接口格式无效")
        return value


def _identity(info):
    frame = _api("/api/v1/state")
    if frame.get("robot_id") != info["robot_id"] or frame.get("source_kind") != "ros2":
        raise ValueError("8891接口身份与本采集端不符")
    return frame


def _inactive(info):
    _identity(info)
    value = _api("/api/v1/factory/segments")
    if "active_segment_id" not in value:
        raise ValueError("无法确认采集端记录状态")
    if value.get("fault") or any(s.get("state") == "recording" for s in value.get("segments", ())):
        raise ValueError("机器人仍有活动记录或记录异常，请先核对状态")
    if value["active_segment_id"]:
        raise ValueError("机器人仍有活动测试记录，请在上位机结束记录后再停止或卸载")


def _stop(root, *, check_active=True, graceful_only=False):
    token = _process(root)
    if token is None:
        return
    info, _ = _current(root)
    if check_active:
        _inactive(info)
    pid = token["pid"]
    # Recheck kernel starttime and argv immediately before every signal.
    if _process(root) == token:
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if _process(root) is None:
            (root / "process.json").unlink(missing_ok=True)
            return
        time.sleep(.1)
    if _process(root) == token:
        if graceful_only:
            raise ValueError("采集端未正常退出，自动更新已停止，请核对进程")
        os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and _process(root) is not None:
        time.sleep(.1)
    if _process(root) is not None:
        raise ValueError("本采集端进程尚未退出，未删除安装或数据")
    (root / "process.json").unlink(missing_ok=True)


def _upload_directory(home, robot_id):
    path = _plain_parents(home / UPLOAD, home)
    if not path.is_dir():
        return None
    try:
        owner = _owned(path)
        if owner.get("robot_id") != robot_id:
            return None
        return path
    except (OSError, ValueError):
        return None


def _legacy(home, robot_id=None):
    """Recognise only independently-installed old observers with matching identity."""
    base = _plain_parents(home / ".local/share/rp1-monitor", home)
    if not base.is_dir():
        return []
    result = []
    for path in sorted(base.iterdir()):
        if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid():
            continue
        try:
            installation = _json(path / "installation.json")
            config = _json(path / "observer-config.json")
            identity = installation.get("robot_id")
            verified = installation.get("verified", {})
            if (installation.get("standalone_dependencies") is not True
                    or not identity or identity != config.get("robot_id")
                    or robot_id is not None and identity != robot_id
                    or verified.get("package") != "0.4.0"):
                continue
            module = Path(verified.get("module", ""))
            dependencies = Path(installation.get("dependency_directory", ""))
            if (not module.is_absolute() or not module.is_relative_to(path / ".venv")
                    or module.name != "__init__.py" or module.parent.name != "rp1_robot"
                    or module.is_symlink() or not module.is_file()
                    or not dependencies.is_relative_to(path)
                    or not dependencies.is_dir() or not (path / "profile.json").is_file()):
                continue
            _plain_parents(module.parent, path)
            _plain_parents(dependencies, path)
            result.append({"path": str(path), "robot_id": identity,
                           "version": verified["package"], "running": _legacy_running(path)})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return result


def _legacy_running(path):
    prefix = str(path).encode() + b"/"
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            args = (process / "cmdline").read_bytes().split(b"\0")
            if any(arg.startswith(prefix) for arg in args):
                return True
        except (OSError, ValueError):
            pass
    return False


def _validate_sample_sn(value):
    if not isinstance(value, str):
        raise ValueError("请填写样品 SN")
    value = value.strip()
    if not 1 <= len(value) <= 96 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("样品 SN 不能为空、超过 96 个字符或含控制字符")
    return value


def _stored_sample_sn(info):
    value = info.get("sample_sn")
    return None if value is None else _validate_sample_sn(value)


def _sample_location(home, root, robot_id):
    _plain_parents(root, home)
    if root.exists():
        if _owned(root).get("robot_id") != robot_id:
            raise ValueError("机器人编号与采集端目录归属不一致")
        if not (root / "installation.json").exists():
            return None
        info, _ = _current(root)
        if info["robot_id"] != robot_id:
            raise ValueError("机器人编号与采集端安装记录不一致")
        return root / "installation.json"
    candidates = _legacy(home, robot_id)
    if len(candidates) > 1:
        raise ValueError("发现多份同编号旧安装，无法确定样品 SN 的归属")
    return Path(candidates[0]["path"]) / "installation.json" if candidates else None


def _sample_identity(home, root, robot_id):
    """Read the sample bound to this collector. Pre-SN installs have no binding."""
    path = _sample_location(home, root, robot_id)
    return _stored_sample_sn(_json(path)) if path else None


# The reviewed start-observer.sh selects these cores in its own taskset child.
# Neither SSH's inherited mask nor the machine's CPU count tells us its result.
COLLECTOR_CPUS = (1, 2, 3, 7)


def _collector_affinity(process):
    if process:
        try:
            return sorted(os.sched_getaffinity(process["pid"]))
        except OSError:
            return None
    return None


def _check_launch():
    """Probe only a disposable child. Never repin the SSH session or a running collector."""
    tools = {name: shutil.which(name) for name in ("taskset", "flock", "nice", "bash", "env")}
    missing = [name for name, path in tools.items() if not path]
    if missing:
        raise ValueError("主控缺少采集端启动工具 " + "、".join(missing) + "，请核对系统工具和 PATH")
    wanted = ",".join(map(str, COLLECTOR_CPUS))
    try:
        check = subprocess.run(
            [tools["taskset"], "--cpu-list", wanted, sys.executable, "-I", "-B", "-c",
             "import os; print(','.join(map(str, sorted(os.sched_getaffinity(0)))))"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("主控无法完成采集端 CPU 启动预检，请核对 taskset 与 Python") from exc
    actual = check.stdout.strip().decode("ascii", "replace")
    if check.returncode or actual != wanted:
        current = actual if not check.returncode and re.fullmatch(r"[0-9,]{1,50}", actual) else "未取得"
        raise ValueError(f"主控启动子进程无法使用约定 CPU {wanted}，实测 {current}，请核对在线核和分核限制")


def _status(root):
    if not root.exists():
        return {"installed": False, "running": False, "root": str(root), "delete_paths": []}
    marker = _owned(root)
    if not (root / "installation.json").exists():
        return {"installed": False, "incomplete": True, "running": False,
                "root": str(root), "robot_id": marker.get("robot_id"),
                "delete_paths": [str(root)], "log_path": str(root / "installation.log")}
    info, release = _current(root)
    process = _process(root)
    return {"installed": True, "running": process is not None,
            "version": info["version"], "robot_id": info["robot_id"], "sample_sn": _stored_sample_sn(info),
            "bundle_sha256": info.get("bundle_sha256"),
            "root": str(root), "release_path": str(release),
            "log_path": str(root / "observer.log"),
            "delete_paths": [str(root)], "pid": process["pid"] if process else None,
            "cpu_affinity": _collector_affinity(process), "cpu_required": list(COLLECTOR_CPUS), "port": 8891}


def _bundle(home, request):
    name = request.get("bundle_id", "")
    if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{32}", name):
        raise ValueError("上传包编号必须是 UUID 十六进制字符串")
    path = _plain_parents(home / UPLOAD / (name + ".zip"), home)
    expected = request.get("bundle_sha256", "")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("缺少采集包 SHA256")
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_BUNDLE:
        raise ValueError("未找到已上传的独立采集包或大小超限")
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("上传包 SHA256 不匹配，未安装")
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > 2000 or sum(item.file_size for item in members) > 512 * 1024**2:
            raise ValueError("采集包解压大小超限")
        names = set()
        for item in members:
            relative = PurePosixPath(item.filename)
            safe = (item.filename == "manifest.json" or item.filename in SCRIPTS
                    or len(relative.parts) == 2 and relative.parts[0] == "wheelhouse"
                    and re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", relative.name))
            if (not safe or item.filename in names or item.is_dir()
                    or relative.is_absolute() or ".." in relative.parts
                    or "\\" in item.filename or stat.S_ISLNK(item.external_attr >> 16)):
                raise ValueError("采集包包含重复、越界或不允许的文件")
            names.add(item.filename)
        if "manifest.json" not in names:
            raise ValueError("采集包缺少 manifest.json")
        manifest = json.loads(archive.read("manifest.json"))
        if (manifest.get("schema") != 1 or manifest.get("package") != PRODUCT
                or manifest.get("python") != list(sys.version_info[:2])
                or manifest.get("machine") != platform.machine()):
            raise ValueError("采集包产品、Python 或处理器架构与机器人不匹配")
        version = manifest.get("version", "")
        if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,79}", version):
            raise ValueError("采集包版本无效")
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != names - {"manifest.json"}:
            raise ValueError("采集包文件清单不完整")
        for name, expected in files.items():
            if hashlib.sha256(archive.read(name)).hexdigest() != expected:
                raise ValueError("采集包内容校验失败")
        if not {"scripts/start-robot.sh", "scripts/observer-fastdds-profile.xml"} <= names:
            raise ValueError("采集包缺少启动脚本")
        if not any(n.startswith("wheelhouse/rp1_monitor_robot-") for n in names):
            raise ValueError("采集包缺少机器人 wheel")
        if not any(n.startswith("wheelhouse/pip-") for n in names):
            raise ValueError("采集包缺少离线 pip 引导 wheel")
    return path, manifest


def _install(root, home, request, *, update, resume=False):
    if update:
        _owned(root)
        if _process(root):
            raise ValueError("请先停止本采集端，再执行更新")
        info, previous = _current(root)
        robot_id = info["robot_id"]
        if robot_id != request.get("robot_id") or _owned(root).get("robot_id") != robot_id:
            raise ValueError("待更新的机器人编号已变化，请刷新状态")
        if "sample_sn" in request:
            raise ValueError("更新保留已登记的样品 SN，修改请使用单独的登记操作")
        sample_sn = _stored_sample_sn(info)
    else:
        if root.exists() and not resume:
            raise ValueError("采集端目录已存在，请先核对或选择更新")
        previous = None
        robot_id = request.get("robot_id", "")
        if not isinstance(robot_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", robot_id):
            raise ValueError("请填写机器人编号")
        sample_sn = _validate_sample_sn(request.get("sample_sn"))
    legacy = _legacy(home, robot_id) if not update else []
    if any(item["running"] for item in legacy):
        raise ValueError("检测到该机器人旧采集端仍在运行，请先手动停止旧采集端")
    if not previous and len(legacy) > 1:
        raise ValueError("发现多份同身份旧安装，请先核对后保留一份再安装")
    if legacy:
        previous = Path(legacy[0]["path"])
        legacy_sn = _stored_sample_sn(_json(previous / "installation.json"))
        if legacy_sn is not None and legacy_sn != sample_sn:
            raise ValueError("样品 SN 与原采集端登记值不同，请先刷新状态并核对")
    bundle, manifest = _bundle(home, request)
    ros_setup = request.get("ros_setup", "/opt/ros/jazzy/setup.bash")
    if previous:
        config = _json(previous / "observer-config.json")
        if (set(config) - CONFIG_KEYS or config.get("robot_id") != robot_id
                or not all(isinstance(value, str) for value in config.values())):
            raise ValueError("旧采集端配置含未知字段或身份无效，未安装")
        for key in CONFIG_KEYS:
            config.setdefault(key, "")
        ros_setup = config["ros_setup"]
    elif ros_setup not in {"/opt/ros/jazzy/setup.bash", "/opt/ros/humble/setup.bash"}:
        raise ValueError("请选择机器人已安装的 Jazzy 或 Humble")
    if not Path(ros_setup).is_file():
        raise ValueError("机器人未安装所选 ROS 环境，未修改系统软件")
    if not update and not resume:
        root.mkdir(mode=0o700)
        owner = {"schema": 1, "product": PRODUCT, "robot_id": robot_id}
        if request.get("bound_machine"):
            owner["machine"] = request["bound_machine"]
        _write(root / MARKER, owner)
    release = root / "releases" / uuid.uuid4().hex
    release.mkdir(parents=True, mode=0o700)
    try:
        with zipfile.ZipFile(bundle) as archive:
            archive.extractall(release)
        venv.EnvBuilder(system_site_packages=True, with_pip=False).create(release / ".venv")
        python = release / ".venv/bin/python"
        wheels = release / "wheelhouse"
        pip_wheels = list(wheels.glob("pip-*.whl"))
        if len(pip_wheels) != 1:
            raise ValueError("采集包必须包含唯一的离线 pip 引导 wheel")
        bootstrap = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('pip',run_name='__main__')"
        command = [str(python), "-I", "-B", "-c", bootstrap, str(pip_wheels[0]),
                   "install", "--no-index", "--find-links", str(wheels), "--only-binary=:all:",
                   "--ignore-installed", "--disable-pip-version-check", "--no-cache-dir",
                   "--no-compile", PRODUCT + "==" + manifest["version"]]
        with (root / "installation.log").open("ab") as log:
            subprocess.run(command, check=True, stdout=log, stderr=subprocess.STDOUT,
                           timeout=180, env={**{key: value for key, value in os.environ.items()
                           if not key.startswith("PIP_")}, "PIP_CONFIG_FILE": "/dev/null"})
        verify = """import importlib,sys,pathlib
root=pathlib.Path(sys.argv[1]).resolve()
for name in ('rp1_robot','pydantic','httpx','websockets','fastapi','uvicorn'):
 m=importlib.import_module(name)
 assert pathlib.Path(m.__file__).resolve().is_relative_to(root), name+'依赖来自安装外部'
from rp1_robot.profiles import RobotProfile,profile_json
if not (root.parent/'profile.json').exists():
 (root.parent/'profile.json').write_text(profile_json(RobotProfile(robot_id=sys.argv[2])))
"""
        # Do not import ROS, construct an agent or probe any hardware during installation.
        subprocess.run([str(python), "-I", "-B", "-c", verify, str(release / ".venv"), robot_id],
                       check=True, capture_output=True, timeout=20)
        if previous:
            for name in ("profile.json", "observer-config.json"):
                source = previous / name
                if source.is_symlink() or not source.is_file():
                    raise ValueError("旧版配置不安全，未切换版本")
                shutil.copyfile(source, release / name)
            _write(release / "observer-config-validated.json", config)
            (release / "observer-config-validated.json").replace(release / "observer-config.json")
            check_profile = "from rp1_robot.profiles import RobotProfile;import pathlib,sys;assert RobotProfile.model_validate_json(pathlib.Path(sys.argv[1]).read_text()).robot_id==sys.argv[2], '设备档案身份不符'"
            subprocess.run([str(python), "-I", "-B", "-c", check_profile,
                            str(release / "profile.json"), robot_id], check=True,
                           capture_output=True, timeout=20)
        else:
            config = {"robot_id": robot_id, "ros_setup": ros_setup, "dds_profile": "",
                      "rmw_implementation": "rmw_fastrtps_cpp", "fastdds_xml": "1",
                      "ros_domain_id": "", "tui_executor": ""}
            _write(release / "observer-config.json", config)
        _plain_parents(root / "state", root)
        (root / "state").mkdir(mode=0o700, exist_ok=True)
        (release / "state").symlink_to(root / "state", target_is_directory=True)
        shutil.copyfile(release / "scripts/start-robot.sh", release / "start-observer.sh")
        shutil.copyfile(release / "scripts/observer-fastdds-profile.xml", release / "observer-fastdds-profile.xml")
        for name in ("start-observer.sh", "observer-config.json", "profile.json"):
            (release / name).chmod(0o700 if name.endswith(".sh") else 0o600)
        _write(root / "installation.json", {"release": release.name, "version": manifest["version"],
               "robot_id": robot_id, "sample_sn": sample_sn, "bundle_sha256": request["bundle_sha256"]})
        # The pointer is committed. Cleanup cannot turn a successful install into
        # rollback of its now-current release if the upload directory is read-only.
        with contextlib.suppress(OSError):
            bundle.unlink()
    except BaseException:
        # Remove only the newly-created release; existing data and current pointer remain intact.
        shutil.rmtree(release)
        raise
    return _status(root)


def _start(root, *, automatic=False):
    _owned(root)
    info, release = _current(root)
    existing = _process(root)
    if existing:
        _identity(info)
        if not _owns_listener(existing["pid"]):
            raise ValueError("8891 监听并非本采集进程持有，未认定已启动")
        return _status(root)
    if _port_open():
        raise ValueError("8891 已有其他进程监听，请先核对旧采集端；未停止或覆盖原进程")
    _check_launch()
    env = {key: value for key, value in os.environ.items()
           if key not in {"PYTHONPATH", "PYTHONHOME"}}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with (root / "observer.log").open("ab") as log:
        child = subprocess.Popen(["bash", str(release / "start-observer.sh")], cwd=release,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, close_fds=True, env=env)
    fields = Path(f"/proc/{child.pid}/stat").read_text().rsplit(")", 1)[1].split()
    _write(root / "process.json", {"pid": child.pid, "start_time": fields[19]})
    deadline = time.monotonic() + 25
    try:
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise ValueError("采集端启动后退出，请查看 observer.log")
            try:
                _identity(info)
                token = _process(root)
                if token and _owns_listener(token["pid"]):
                    actual = os.sched_getaffinity(token["pid"])
                    if actual != set(COLLECTOR_CPUS):
                        raise RuntimeError("采集进程 CPU 亲和不符合约定，已回收新进程")
                    return _status(root)
            except (OSError, ValueError):
                pass
            time.sleep(.25)
        raise ValueError("25 秒内未确认采集接口就绪，已回收本次新启动进程，请查看 observer.log")
    except BaseException:
        _stop(root, check_active=False, graceful_only=automatic)
        raise


def _observer_version(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\+(\d{8})\.(\d+))?", str(value))
    if not match:
        raise ValueError("无法判断采集端版本先后，请人工核对")
    return tuple(int(x or 0) for x in match.groups())


# This archive is independent of removable collector releases, logs, and raw evidence.
_LATEST_DIRECTORY = ".local/share/rp1-factory-results"
_LATEST_BYTES = 8 * 1024**2
_LATEST_SOURCES = {"ros2", "human", "hardware", "socketcan", "version_bound_encoder_observation",
                   "version_bound_zero_reference_observation"}
MOTOR_RESULT_KEYS = {"SYS-003", "SYS-004"}
MAX_MOTOR_SUMMARY_BYTES = 2 * 1024**2


def legacy_summary_fields(fields):
    """Reproduce the original field projection, including its exact truncation marker."""
    data = dict(fields)
    for key, value in fields.items():
        limit = 4000 if key in {"actual_result", "criterion", "notes", "soc_summary"} else 256
        if isinstance(value, str) and len(value) > limit:
            data[key] = value[:limit - 10] + "…（摘要已截短）"
    return data


def board_rank(row):
    """Select one frozen assessment. Robot report timestamps may predate a reimage."""
    batch = row.get("board_batch")
    if not isinstance(batch, str) or not re.fullmatch("[0-9a-f]{64}", batch):
        return None
    try:
        stamp = datetime.fromisoformat(row.get("board_assessed_at", ""))
    except (TypeError, ValueError):
        return None
    return (stamp, batch) if stamp.tzinfo else None


def _tested_at(entry, order):
    stamp = entry["row"].get("tested_at", entry["observed_at"])
    if stamp == entry["observed_at"]:
        return order[0]
    if not isinstance(stamp, str) or len(stamp) > 64:
        raise ValueError("实测时间无效")
    parsed = datetime.fromisoformat(stamp.removesuffix("Z") + ("+00:00" if stamp.endswith("Z") else ""))
    if parsed.tzinfo is None:
        raise ValueError("实测时间缺少时区")
    return parsed


def prefer_latest(entry, order, previous, previous_order):
    """Compare frozen measurements before edits, uploads or receipt completeness."""
    measured, prior = _tested_at(entry, order), _tested_at(previous, previous_order)
    if entry["row_key"].split("/")[0] == "SYS-001":
        new, old = board_rank(entry["row"]), board_rank(previous["row"])
        measured = new[0] if new else measured
        prior = old[0] if old else prior
        if measured == prior and new != old:
            return new is not None and (old is None or new > old)
    if measured != prior:
        return measured > prior
    if order[0] == previous_order[0] and entry["row_key"] in MOTOR_RESULT_KEYS:
        row, old = entry["row"], previous["row"]
        if row != old:
            if legacy_summary_fields(row) == old:
                return True
            if legacy_summary_fields(old) == row:
                return False
    return order > previous_order


def _latest_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _latest_order(entry, sn, robot_id):
    if not isinstance(entry, dict) or set(entry) != {"row_key", "observed_at", "record_id", "row"}:
        raise ValueError("机器人测试结果摘要字段不完整")
    key, row, record_id = entry["row_key"], entry["row"], entry["record_id"]
    if (not isinstance(key, str) or not re.fullmatch(r"SYS-[0-9]{3}(?:/[A-Za-z0-9_.-]{1,80})?", key)
            or not isinstance(record_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", record_id)
            or not isinstance(row, dict) or row.get("row_key") != key or row.get("sample_id") != sn
            or row.get("robot_id") != robot_id or row.get("source_kind") not in _LATEST_SOURCES
            or row.get("verdict") not in {"通过", "不通过", "中断", "待复核", "不适用"}):
        raise ValueError("测试结果的项目、样品、机器人、来源或结论不匹配")
    stamp = entry["observed_at"]
    if not isinstance(stamp, str) or len(stamp) > 64:
        raise ValueError("测试结果缺少实测或判定的原始时间")
    observed = datetime.fromisoformat(stamp.removesuffix("Z") + ("+00:00" if stamp.endswith("Z") else ""))
    limit = MAX_MOTOR_SUMMARY_BYTES if key in MOTOR_RESULT_KEYS else 128 * 1024
    if observed.tzinfo is None or len(_latest_bytes(entry)) > limit:
        raise ValueError(f"测试结果需要带时区时间，并且单项摘要不得超过{limit // 1024} KiB")
    _tested_at(entry, (observed, record_id))
    return observed, record_id


def _factory_latest(home, root, request):
    """Resolve the binding and merge one snapshot while holding the collector management lock."""
    robot_id = request["robot_id"]
    sn = _sample_identity(home, root, robot_id)
    incoming = request.get("entries", [])
    expected = request.get("sn")
    if not isinstance(incoming, list) or len(incoming) > 128:
        raise ValueError("每次最多同步128项机器人测试摘要")
    if (expected is not None and expected != sn) or (incoming and (not sn or expected != sn)):
        raise ValueError("机器人当前登记的样品SN与请求不匹配，请重新读取机器人结果")
    result = {"robot_id": robot_id, "sn": sn, "entries": []}
    if sn is None:
        return result
    if incoming:
        header = _ledger_header(_results_directory(home), robot_id)
        if header and header["sn"] != sn:
            raise ValueError("采集端与机器人档案的 SN 不一致，已暂停写入测试摘要")
    result["entries"] = _merge_latest(home, robot_id, sn, incoming)
    return result


def _results_directory(home):
    directory = _plain_parents(home / _LATEST_DIRECTORY, home)
    if directory.exists() and (not directory.is_dir() or directory.stat().st_uid != os.getuid()
                               or directory.stat().st_mode & 0o077):
        raise ValueError("机器人测试结果目录必须为当前账户私有目录")
    return directory


def _private_bytes(path, limit):
    """Read a file of the private results directory; None when it does not exist."""
    if not path.exists():
        return None
    info = path.stat()
    if (path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > limit):
        raise ValueError("机器人测试结果文件归属、权限或长度无效")
    return path.read_bytes()


def _publish_private(directory, path, data):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".pending-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def _current_board_entries(entries):
    """A partial self-check cannot inherit other runs' results in the legacy view."""
    parent = next((e["row"] for e in entries if e["row_key"] == "SYS-001"), {})
    rank = board_rank(parent)
    return [e for e in entries if not e["row_key"].startswith("SYS-001/")
            or e["row_key"] == "SYS-001/deploy-version" or board_rank(e["row"]) == rank]


def _merge_latest(home, robot_id, sn, incoming):
    """Merge schema 1 summaries (newest per row) and return the saved entries."""
    directory = _plain_parents(home / _LATEST_DIRECTORY, home)
    digest = hashlib.sha256(_latest_bytes([robot_id, sn])).hexdigest()
    path = _plain_parents(directory / (digest + ".json"), home)
    if directory.exists() and (not directory.is_dir() or directory.stat().st_uid != os.getuid()
                               or directory.stat().st_mode & 0o077):
        raise ValueError("机器人测试结果目录必须为当前账户私有目录")
    saved = []
    if path.exists():
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size > _LATEST_BYTES):
            raise ValueError("机器人测试结果文件归属、权限或长度无效")
        snapshot = json.loads(path.read_bytes())
        if (not isinstance(snapshot, dict) or snapshot.get("schema") != 1
                or snapshot.get("sn") != sn or snapshot.get("robot_id") != robot_id
                or not isinstance(snapshot.get("entries"), list)):
            raise ValueError("机器人测试结果文件身份或格式不匹配")
        saved = snapshot["entries"]
    heads = {}
    for entry in saved:
        order = _latest_order(entry, sn, robot_id)
        if entry["row_key"] in heads:
            raise ValueError("机器人测试结果档案包含重复项目")
        heads[entry["row_key"]] = (order, entry)
    changed = False
    for entry in incoming:
        order = _latest_order(entry, sn, robot_id)
        previous = heads.get(entry["row_key"])
        if previous and previous[1]["record_id"] == entry["record_id"] and previous[1] != entry:
            raise ValueError("同一条测试记录携带不同内容，请重新读取原始结果")
        if previous is None or prefer_latest(entry, order, previous[1], previous[0]):
            heads[entry["row_key"]] = (order, entry)
            changed = True
    entries = [heads[key][1] for key in sorted(heads)]
    if changed:
        data = _latest_bytes({"schema": 1, "robot_id": robot_id, "sn": sn, "entries": entries})
        if len(heads) > 512 or len(data) > _LATEST_BYTES:
            raise ValueError("样品测试结果摘要超过机器人保存上限")
        directory.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".pending-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, path)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temporary.unlink(missing_ok=True)
    return _current_board_entries(entries)


# Schema 2: an archive header that survives collector reinstalls (it is not inside MANAGED)
# and an immutable, content-addressed event file per robot and sample. Any desktop may read and
# append; appends are unions, so the order of writers does not matter. The hash rules must
# match rp1_monitor.factory_ledger (and the backend's ledger_core) exactly.
_LEDGER_SCHEMA = 2
_LEDGER_EVENTS = 4096
_LEDGER_BYTES = 8 * 1024**2
_LEDGER_FILE_BYTES = 9 * 1024**2  # read guard; writes stay under _LEDGER_BYTES
_LEDGER_SUMMARY = 64 * 1024
_LEDGER_HASHED = ("sn", "cycle_id", "row_key", "kind", "verdict", "hlc", "parents", "origin", "operator",
                  "summary_sha256", "evidence", "legacy_record_id")
_LEDGER_KEYS = set(_LEDGER_HASHED) | {"event_id", "summary"}
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _ledger_canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _ledger_event(raw, sn):
    """Check identity and content hash only; projection rules stay on the desktop and backend."""
    if not isinstance(raw, dict) or not set(_LEDGER_HASHED) <= set(raw) or set(raw) - _LEDGER_KEYS:
        raise ValueError("测试事件字段不完整")
    if raw["sn"] != sn or not isinstance(raw["cycle_id"], str) or not raw["cycle_id"].startswith(sn + "#"):
        raise ValueError("测试事件的样品或轮次与机器人档案不一致")
    if (not isinstance(raw["row_key"], str)
            or not re.fullmatch(r"SYS-[0-9]{3}(?:/[A-Za-z0-9_.-]{1,64})?", raw["row_key"])
            or raw["kind"] not in ("measurement", "manual", "void")
            or not isinstance(raw["parents"], list) or not isinstance(raw["evidence"], list)
            or not all(isinstance(x, str) and _HEX64.fullmatch(x) for x in raw["parents"] + raw["evidence"])):
        raise ValueError("测试事件内容无效")
    identifier = hashlib.sha256(_ledger_canonical({k: raw[k] for k in _LEDGER_HASHED})).hexdigest()
    if raw.get("event_id") != identifier:
        raise ValueError("测试事件编号与内容不符，拒绝写入机器人")
    summary = raw.get("summary")
    if summary is not None:
        body = _ledger_canonical(summary)
        limit = MAX_MOTOR_SUMMARY_BYTES if raw["row_key"] in MOTOR_RESULT_KEYS else _LEDGER_SUMMARY
        if len(body) > limit or hashlib.sha256(body).hexdigest() != raw["summary_sha256"]:
            raise ValueError("测试事件摘要与哈希不符或过大")
    return {key: raw.get(key) for key in sorted(_LEDGER_KEYS)}


def _fingerprints():
    """os_instance_id changes on reimage; hw_fingerprint should survive it (best available source)."""
    os_instance = None
    try:
        machine = Path("/etc/machine-id").read_text().strip()
        if machine:
            os_instance = hashlib.sha256(("rp1-os:" + machine).encode()).hexdigest()
    except OSError:
        pass
    sources = [("serial", Path("/proc/device-tree/serial-number")),
               ("serial", Path("/sys/firmware/devicetree/base/serial-number")),
               ("product_uuid", Path("/sys/class/dmi/id/product_uuid")),
               ("board_serial", Path("/sys/class/dmi/id/board_serial"))]
    try:
        nets = sorted(Path("/sys/class/net").iterdir())
    except OSError:
        nets = []
    sources += [("mac", net / "address") for net in nets if (net / "device").exists()]
    for kind, path in sources:
        try:
            value = path.read_bytes().replace(b"\x00", b"").strip().decode("ascii", "replace")
        except OSError:
            continue
        if value and value not in {"00:00:00:00:00:00", "None", "Default string", "To be filled by O.E.M."}:
            return os_instance, hashlib.sha256(("rp1-hw:" + kind + ":" + value).encode()).hexdigest()
    return os_instance, None


def _ledger_header(directory, robot_id):
    raw = _private_bytes(directory / "identity.json", 64 * 1024)
    if raw is None:
        return None
    header = json.loads(raw)
    if (not isinstance(header, dict) or header.get("schema") != _LEDGER_SCHEMA
            or not isinstance(header.get("archive_id"), str) or not isinstance(header.get("sn"), str)):
        raise ValueError("机器人测试档案头格式无效")
    if header.get("robot_id") != robot_id:
        raise ValueError("机器人测试档案登记的机器人编号与当前连接不一致，请核对后再操作")
    return header


def _ledger_path(directory, robot_id, sn):
    digest = hashlib.sha256(_latest_bytes([robot_id, sn])).hexdigest()
    return directory / ("ledger-" + digest + ".json")


def _ledger_events(directory, robot_id, sn):
    raw = _private_bytes(_ledger_path(directory, robot_id, sn), _LEDGER_FILE_BYTES)
    if raw is None:
        return {}
    archive = json.loads(raw)
    if (not isinstance(archive, dict) or archive.get("schema") != _LEDGER_SCHEMA
            or archive.get("sn") != sn or archive.get("robot_id") != robot_id
            or not isinstance(archive.get("events"), list)):
        raise ValueError("机器人测试事件档案身份或格式不匹配")
    return {event["event_id"]: event for event in (_ledger_event(e, sn) for e in archive["events"])}


def _capture_deployment(home, root, request):
    """Persist verified observations on this robot, independently of the deployed checkout."""
    from .deploy_revision import inspect

    sn = _validate_sample_sn(request.get("sn"))
    robot = request["robot_id"]
    capture_id = str(uuid.UUID(request["capture_id"]))
    directory = _results_directory(home)
    header = _ledger_header(directory, robot)
    bindings = {value for value in (_sample_identity(home, root, robot), (header or {}).get("sn")) if value}
    if bindings != {sn}:
        raise ValueError("请核对机器人已登记的样品 SN 与当前上位机所选 SN 一致")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _plain_parents(directory / "deploy-versions.sqlite", home)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("机器人部署版本库的归属或权限异常")
    finally:
        os.close(fd)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS deploy_versions(
            seq INTEGER PRIMARY KEY, capture_id TEXT NOT NULL UNIQUE,
            sn TEXT NOT NULL, robot_id TEXT NOT NULL, commit_id TEXT NOT NULL,
            source TEXT NOT NULL, recorded_at TEXT NOT NULL)""")
        saved = db.execute("SELECT sn,robot_id,commit_id,source FROM deploy_versions WHERE capture_id=?",
                           (capture_id,)).fetchone()
        if saved:
            if saved[:2] != (sn, robot):
                raise ValueError("部署版本回执与 SN 或机器人不一致")
            value = {"commit_id": saved[2], "source": saved[3]}
        else:
            value = inspect(home / "roboparty_deploy")
            if value["source"] in ("git", "scp_manifest"):
                db.execute("""INSERT INTO deploy_versions(capture_id,sn,robot_id,commit_id,source,recorded_at)
                    VALUES(?,?,?,?,?,?)""", (capture_id, sn, robot, value["commit_id"], value["source"],
                                             datetime.now().astimezone().isoformat(timespec="microseconds")))
    return {**value, "saved_on_robot": value["source"] in ("git", "scp_manifest"),
            "capture_id": capture_id, "sn": sn, "robot_id": robot}


def _head_archive(directory, path, request, header, installed_sn):
    """Append SYS-016 records beside the ledger, never to the body verdicts."""
    from .head_archive import merge

    sn, robot = request.get("sn"), request["robot_id"]
    if not header or not sn or sn != header["sn"] or sn != installed_sn:
        raise ValueError("交互头档案与当前机器人登记的 SN 不一致")
    incoming = request.get("events", [])
    if not isinstance(incoming, list) or len(incoming) > 256:
        raise ValueError("每次最多追加 256 条交互头记录")
    raw = _private_bytes(path, _LEDGER_BYTES)
    saved = json.loads(raw) if raw is not None else []
    records = merge(sn, robot, saved, incoming)
    if len(records) > len({row["id"] for row in saved}):
        data = _ledger_canonical(list(records.values()))
        if len(data) > _LEDGER_BYTES:
            raise ValueError("交互头档案已达到容量上限，保留本机原件")
        _publish_private(directory, path, data)
        if _private_bytes(path, _LEDGER_BYTES) != data:
            raise ValueError("交互头记录落盘回读不一致")
    return {"sn": sn, "robot_id": robot, "archive_id": header["archive_id"], "events": list(records.values())}


def _wireless_archive(directory, path, request, header, installed_sn):
    """Keep per-SN retests outside the required verdicts and their submission digest."""
    from .wifi_archive import merge

    sn, robot = request.get("sn"), request["robot_id"]
    if not header or not sn or sn != header["sn"] or sn != installed_sn:
        raise ValueError("无线档案与当前机器人登记的 SN 不一致")
    incoming = request.get("events", [])
    if not isinstance(incoming, list) or len(incoming) > 256:
        raise ValueError("每次最多追加 256 条无线测量")
    raw = _private_bytes(path, _LEDGER_BYTES)
    saved = json.loads(raw) if raw is not None else []
    records = merge(sn, robot, saved, incoming)
    if len(records) > len({row["measurement_id"] for row in saved}):
        data = _ledger_canonical(list(records.values()))
        if len(data) > _LEDGER_BYTES:
            raise ValueError("无线档案已达到容量上限，请保留本机原件")
        _publish_private(directory, path, data)
    return {"sn": sn, "robot_id": robot, "archive_id": header["archive_id"], "events": list(records.values())}


def _review_serial(home, root, request, header, installed, hw, os_id, now):
    from .wifi_archive import merge

    robot = request["robot_id"]
    source = _validate_sample_sn(request.get("source_sn"))
    target = _validate_sample_sn(request.get("sn"))
    if (not header or source == target or installed not in (source, target)
            or header["sn"] not in (source, target) or not hw or not os_id
            or hw != request.get("expected_hw_fingerprint") or os_id != request.get("expected_os_instance_id")
            or (not request.get("review_archive_change") and (
                header.get("hw_fingerprint") != hw or header.get("os_instance_id") != os_id))
            or (header.get("last_submission") and header["sn"] == source)):
        raise ValueError("实机身份或已签发记录不允许合并，请重新核对")
    directory = _results_directory(home)
    if "identity_proof" in request:
        from .collector_maintenance import check_review

        original = check_review(home, root, request)
    def snapshot(sn):
        events = _ledger_events(directory, robot, sn)
        if any(e["cycle_id"] != sn + "#1" for e in events.values()):
            raise ValueError("机器人已有其他测试轮次，请人工核对")
        raw = _private_bytes(_ledger_path(directory, robot, sn).with_suffix(".wireless.json"), _LEDGER_BYTES)
        wifi = merge(sn, robot, json.loads(raw) if raw is not None else [])
        return dict(events=list(events.values()), legacy_entries=_merge_latest(home, robot, sn, []),
                    wireless=list(wifi.values()))
    old, current = snapshot(source), snapshot(target)
    proof = hashlib.sha256(_ledger_canonical([installed, header, old, current])).hexdigest()
    if request["op"] == "correct_sn":
        if proof != request.get("proof"):
            raise ValueError("核对期间机器人记录已变化，请重新同步")
        _inactive(_current(root)[0])
        path = _sample_location(home, root, robot)
        if "identity_proof" in request:
            # Preserve the exact pre-change metadata in the private archive, never overwrite a backup.
            backup = _plain_parents(directory / ("identity-before-" + request["identity_proof"] + ".json"), home)
            previous = _latest_bytes(dict(header=header, installation=original))
            existing = _private_bytes(backup, 1024 * 1024)
            if existing is None:
                _publish_private(directory, backup, previous)
            elif existing != previous:
                raise ValueError("身份备份内容冲突，请先核对原件")
        if installed != target or "identity_proof" not in request:
            _write(path, {**_json(path), "sample_sn": target})
        if header["sn"] != target or "identity_proof" not in request:
            header = dict(header, sn=target, corrected_from=source, sn_bound_at=now,
                          hw_fingerprint=hw, os_instance_id=os_id,
                          sn_bound_by=str(request.get("bound_by") or "")[:128])
            _publish_private(directory, directory / "identity.json", _latest_bytes(header))
    return dict(robot_id=robot, header=header, proof=proof, source_sn=source, sn=target,
                target_wireless=current["wireless"], target_events=current["events"], **old)


def _factory_ledger(home, root, request):
    """Read, bind, append or note a submission in the schema 2 archive under the management lock."""
    robot_id = request["robot_id"]
    op = request.get("op", "read")
    if op not in {"read", "bind", "append", "note_submission", "wireless", "interactive_head", "review_sn", "correct_sn"}:
        raise ValueError("不支持的机器人测试档案操作")
    directory = _results_directory(home)
    header = _ledger_header(directory, robot_id)
    os_instance, hardware = _fingerprints()
    installed_sn = _sample_identity(home, root, robot_id) if root.exists() else None
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    current_archive = header["archive_id"] if header else None
    if op != "read" and request.get("expected_archive_id") != current_archive:
        raise ValueError("机器人测试档案已被其他上位机更新，请重新读取后再操作")
    if op in ("review_sn", "correct_sn"):
        return _review_serial(home, root, request, header, installed_sn, hardware, os_instance, now)
    # The collector registration can change without changing the archive id. Check
    # it again under the same lock as the write, including a delayed first bind.
    if installed_sn and op != "read":
        target_sn = request.get("sn") if op == "bind" else (header or {}).get("sn")
        if target_sn and target_sn != installed_sn:
            raise ValueError("采集端登记的 SN 与待写入档案不一致，请重新读取并核对")
    if op == "bind":
        sn = _validate_sample_sn(request.get("sn"))
        if request.get("expected_hw_fingerprint") is not None and (
                request["expected_hw_fingerprint"] != hardware
                or request.get("expected_os_instance_id") != os_instance
                or (installed_sn or (header or {}).get("sn")) != sn
                or (header and header["sn"] != sn)):
            raise ValueError("核对期间主控、系统或整机 SN 发生变化，请重新读取")
        reset = request.get("reset") is True or header is None
        same_sample = header is not None and header["sn"] == sn and not reset
        header = {
            "schema": _LEDGER_SCHEMA, "min_reader": _LEDGER_SCHEMA, "robot_id": robot_id, "sn": sn,
            "archive_id": str(uuid.uuid4()) if reset else header["archive_id"],
            "created_at": now if reset else header["created_at"],
            "os_instance_id": os_instance, "hw_fingerprint": hardware,
            "sn_bound_at": header["sn_bound_at"] if same_sample else now,
            "sn_bound_by": str(request.get("bound_by") or "")[:128],
            "last_submission": header.get("last_submission") if same_sample else None,
        }
        _publish_private(directory, directory / "identity.json", _latest_bytes(header))
    sn = header["sn"] if header else installed_sn
    wifi_path = _ledger_path(directory, robot_id, sn).with_suffix(".wireless.json")
    head_path = _ledger_path(directory, robot_id, sn).with_suffix(".head.json")
    if op == "interactive_head":
        if header and header.get("hw_fingerprint") and header["hw_fingerprint"] != hardware:
            raise ValueError("交互头档案与当前主控硬件身份不一致")
        return _head_archive(directory, head_path, request, header, installed_sn)
    if op == "wireless":
        return _wireless_archive(directory, wifi_path, request, header, installed_sn)
    events = _ledger_events(directory, robot_id, sn) if sn else {}
    if op == "append":
        incoming = request.get("events")
        if header is None or request.get("sn") != header["sn"]:
            raise ValueError("机器人尚未建立测试档案或登记的SN不同，请重新读取")
        if not isinstance(incoming, list) or not 1 <= len(incoming) <= 256:
            raise ValueError("每次向机器人写入1到256条测试事件")
        changed, latest = False, []
        for raw in incoming:
            event = _ledger_event(raw, sn)
            known = events.get(event["event_id"])
            if known is None or (known["summary"] is None and event["summary"] is not None):
                events[event["event_id"]] = event
                changed = True
            entry = (event["summary"] or {}).get("entry")
            if isinstance(entry, dict):
                latest.append(entry)
        if changed:
            keep = request.get("cycle_id")
            ordered = sorted(events.values(), key=lambda e: (e["hlc"][0], e["hlc"][1], str(e["hlc"][2]), e["event_id"]))
            data = _latest_bytes({"schema": _LEDGER_SCHEMA, "robot_id": robot_id, "sn": sn, "events": ordered})
            # Over capacity: drop the summary bodies of other cycles first; ids and verdicts stay.
            if len(ordered) > _LEDGER_EVENTS or len(data) > _LEDGER_BYTES:
                ordered = [e if e["cycle_id"] == keep else dict(e, summary=None) for e in ordered]
                data = _latest_bytes({"schema": _LEDGER_SCHEMA, "robot_id": robot_id, "sn": sn, "events": ordered})
            if len(ordered) > _LEDGER_EVENTS or len(data) > _LEDGER_BYTES:
                raise ValueError("机器人测试事件档案超过保存上限，平台与上位机仍保留全部记录")
            _publish_private(directory, _ledger_path(directory, robot_id, sn), data)
            events = {e["event_id"]: e for e in ordered}
        if latest:
            # Derived schema 1 view for desktops that do not read schema 2 yet. The events are
            # already saved; a summary the schema 1 rules reject only stays out of that view.
            try:
                _merge_latest(home, robot_id, sn, latest)
            except ValueError:
                pass
    if op == "note_submission":
        note = request.get("submission")
        if header is None or not isinstance(note, dict):
            raise ValueError("机器人尚未建立测试档案")
        def receipt_order(value):
            sample, _, cycle = str(value.get("cycle_id") or "").rpartition("#")
            revision = str(value.get("revision") or "")
            if (sample != sn or not re.fullmatch(r"[1-9][0-9]{0,3}", cycle)
                    or not re.fullmatch(r"[1-9][0-9]{0,9}", revision)
                    or not isinstance(value.get("report_id"), str) or not 1 <= len(value["report_id"]) <= 128):
                raise ValueError("最近报告与本机 SN 或版本不一致")
            return int(cycle), int(revision)

        current = header.get("last_submission")
        updated = receipt_order(note)
        if current:
            previous = receipt_order(current)
            if updated < previous or (updated == previous and note["report_id"] != current["report_id"]):
                raise ValueError("机器人已保存更新或不同的报告回执，请同步台账")
        header = dict(header, last_submission={key: str(note.get(key) or "")[:128] for key in (
            "cycle_id", "revision", "overall", "report_id", "submitted_at", "station_id")})
        _publish_private(directory, directory / "identity.json", _latest_bytes(header))
    cycle = request.get("cycle_id")
    # Bodies only for the requested cycle keep the SSH reply bounded; ids cover every cycle.
    selected = [e for e in events.values() if e["cycle_id"] == cycle] if cycle else []
    legacy = []
    if sn:
        raw = _private_bytes(directory / (hashlib.sha256(_latest_bytes([robot_id, sn])).hexdigest() + ".json"),
                             _LATEST_BYTES)
        snapshot = json.loads(raw) if raw else {}
        if snapshot.get("sn") == sn and snapshot.get("robot_id") == robot_id:
            legacy = _current_board_entries(snapshot.get("entries") or [])
    return {
        "robot_id": robot_id, "sn": sn, "installed_sn": installed_sn, "header": header,
        "os_instance_id": os_instance, "hw_fingerprint": hardware,
        "os_changed": bool(header and header.get("os_instance_id") and os_instance
                           and header["os_instance_id"] != os_instance),
        "event_ids": sorted(events), "events": sorted(selected, key=lambda e: e["event_id"]),
        "cycles": sorted({e["cycle_id"] for e in events.values()}),
        "legacy_entries": legacy, "has_wireless": wifi_path.exists(), "has_interactive_head": head_path.exists(),
    }


# MTBF run journal of rp1_robot 0.4.3 (``rp1_robot.mtbf_journal``): one append-only JSON Lines
# file per robot beside the factory archive, outside the removable install. The observer appends
# under the same flock, so a desktop may read it or restore events (after a reimage) at any time.
# Event rules come from ``rp1_monitor.mtbf_events``, which the manager sends with this action.
_MTBF_DIRECTORY = _LATEST_DIRECTORY + "/mtbf"
_MTBF_BYTES = 64 * 1024**2
_MTBF_PAGE = 2000
_MTBF_BATCH = 256


def _mtbf_private(path, kind):
    info = os.lstat(path)
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("MTBF运行日志目录或文件必须为当前账户私有")
    return info


def _mtbf_snapshot(path):
    if not os.path.lexists(path):
        return b""
    info = _mtbf_private(path, stat.S_ISREG)
    if info.st_nlink != 1 or info.st_size > _MTBF_BYTES:
        raise ValueError("MTBF运行日志文件链接数或大小无效")
    raw = path.read_bytes()
    return raw[:raw.rfind(b"\n") + 1]


def _mtbf_load(path, robot_id, validate):
    """Always validate every complete row before a write."""
    raw = _mtbf_snapshot(path)
    return _mtbf_decode(raw, robot_id, validate), len(raw)


def _mtbf_decode(raw, robot_id, validate, first=1):
    events = []
    for number, line in enumerate(raw.splitlines(), first):
        if not line.strip():
            continue
        try:
            event = validate(json.loads(line))
        except ValueError as exc:
            raise ValueError(f"MTBF运行日志第{number}行损坏：{exc}") from None
        if event["robot_id"] != robot_id:
            raise ValueError("MTBF运行日志包含其他机器人的事件")
        events.append(event)
    return events


def _mtbf_read_page(raw, robot_id, validate, offset, limit, prefix):
    """Skip JSON decoding only for a prefix already verified by this desktop.
    SHA-256 is recomputed on this snapshot. No offset, ID or mtime alone is trusted.
    A blank or noncanonical file follows the original full-validation path.
    """
    total = raw.count(b"\n")
    canonical_rows = (not raw or raw.startswith(b"{")) and raw.count(b"\n{") == total - 1 and b"\r" not in raw
    if not canonical_rows or offset > total:
        rows = _mtbf_decode(raw, robot_id, validate)
        return {"events": rows[offset:offset+limit], "total": len(rows)}
    start = 0
    for _ in range(offset):
        start = raw.index(b"\n", start) + 1
    match = bool(prefix and hashlib.sha256(memoryview(raw)[:start]).hexdigest() == prefix)
    end, previous = start, start
    for _ in range(min(limit, total - offset)):
        previous, end = end, raw.index(b"\n", end) + 1
    page = _mtbf_decode(raw[start:end], robot_id, validate, offset + 1)
    if not match and offset:
        # A changed prefix may still be valid after a reimage, or contain damage.
        _mtbf_decode(raw[:start], robot_id, validate)
    return {"events": page, "total": total, "prefix_changed": bool(prefix) and not match,
            "prefix": hashlib.sha256(memoryview(raw)[:end]).hexdigest(),
            "overlap_prefix": hashlib.sha256(memoryview(raw)[:previous]).hexdigest()}


def _mtbf_journal(home, request):
    """Read one page of the run journal, or union-append restored events to it."""
    from .mtbf_events import canonical, journal_name, validate

    robot_id = request["robot_id"]
    op = request.get("op", "read")
    offset, limit = request.get("offset", 0), request.get("limit", _MTBF_PAGE)
    if op not in {"read", "append"}:
        raise ValueError("不支持的MTBF运行日志操作")
    if any(not isinstance(value, int) or isinstance(value, bool) for value in (offset, limit)) or (
            offset < 0 or not 1 <= limit <= _MTBF_PAGE):
        raise ValueError("MTBF运行日志分页参数无效")
    incoming = []
    if op == "append":
        raw = request.get("events")
        if not isinstance(raw, list) or not 1 <= len(raw) <= _MTBF_BATCH:
            raise ValueError("每次向机器人写入1到256条MTBF运行事件")
        incoming = [validate(event) for event in raw]
        if any(event["robot_id"] != robot_id for event in incoming):
            raise ValueError("MTBF运行事件不属于该机器人，未写入")
    parent = _plain_parents(home / _LATEST_DIRECTORY, home)
    directory = _plain_parents(home / _MTBF_DIRECTORY, home)
    path = directory / journal_name(robot_id)
    result = {"robot_id": robot_id, "journal": path.name, "offset": offset}
    if not directory.exists():
        if op == "read":
            return {**result, "exists": False, "total": 0, "events": []}
        if not parent.exists():
            parent.mkdir(mode=0o700)
        directory.mkdir(mode=0o700)
    _mtbf_private(directory, stat.S_ISDIR)
    lock = directory / ".journal.lock"
    if lock.is_symlink():
        raise ValueError("MTBF运行日志锁路径不安全")
    if op == "read":
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            snapshot = _mtbf_snapshot(path)
        page = _mtbf_read_page(snapshot, robot_id, validate, offset, limit, request.get("prefix"))
        return {**result, "exists": True, **page}
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        events, complete = _mtbf_load(path, robot_id, validate)
        known = {event["event_id"]: event for event in events}
        added = []
        for event in incoming:
            prior = known.get(event["event_id"])
            if prior is not None:
                if prior != event:
                    raise ValueError("同一MTBF事件编号携带不同内容，未写入机器人")
                continue
            known[event["event_id"]] = event
            added.append(event)
        if added:
            payload = memoryview(b"".join(canonical(event) + b"\n" for event in added))
            if complete + len(payload) > _MTBF_BYTES:
                raise ValueError("MTBF运行日志超过机器人保存上限，上位机与平台仍保留全部记录")
            created = not path.exists()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                os.ftruncate(fd, complete)
                os.lseek(fd, complete, os.SEEK_SET)
                while payload:
                    payload = payload[os.write(fd, payload):]
                os.fsync(fd)
            finally:
                os.close(fd)
            if created:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            events += added
    if op == "append":
        # Every incoming event is on the robot now (it was there already, or was just added).
        return {**result, "exists": True, "total": len(events), "events": [],
                "added": [event["event_id"] for event in added],
                "confirmed": [event["event_id"] for event in incoming]}
    return {**result, "exists": True, "total": len(events), "events": events[offset:offset + limit]}


def _operate(request, *, _home=None):
    """Return a result dictionary; failures raise and never run arbitrary shell input."""
    if not isinstance(request, dict):
        raise ValueError("采集端管理请求必须是对象")
    if os.geteuid() == 0:
        raise ValueError("请使用机器人普通 SSH 用户，不能使用 root 或 sudo")
    home = Path(_home) if _home is not None else Path.home()
    home = home.resolve(strict=True)
    root = _plain_parents(home / MANAGED, home)
    action = request.get("action")
    if action in {"maintenance-probe", "maintenance-apply"}:
        from .collector_maintenance import maintain
        return maintain(home, root, request)
    if action not in {"status", "install", "update", "start", "stop", "uninstall", "set_sample_sn", "factory-latest",
                      "factory-ledger", "capture-deployment", "mtbf-journal", "mtbf-boot"}:
        raise ValueError("不支持的采集端操作")
    selected = request.get("robot_id")
    if selected is not None and (not isinstance(selected, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", selected)):
        raise ValueError("机器人编号无效")
    if action != "status" and not selected:
        raise ValueError("采集端操作必须绑定机器人编号")
    if root.exists():
        owner = _owned(root)
        identity = owner.get("robot_id")
        if (root / "installation.json").exists():
            identity = _current(root)[0]["robot_id"]
        if selected and identity != selected:
            raise ValueError("所选机器人编号与已安装采集端不一致，拒绝操作")
        for relative in ("state", "releases"):
            _plain_parents(root / relative, root)
    if action == "status":
        from .image_environment import observe

        report = _status(root)
        report["environment"] = observe(home)
        identity = report.get("robot_id") or request.get("robot_id")
        report["legacy_installations"] = _legacy(home, identity)
        report["delete_paths"] += [item["path"] for item in report["legacy_installations"]]
        upload = _upload_directory(home, identity)
        if upload:
            report["delete_paths"].append(str(upload))
        return report
    root.parent.mkdir(parents=True, exist_ok=True)
    lock = root.parent / ".rp1-collector-managed.lock"
    if lock.is_symlink():
        raise ValueError("采集端管理锁路径不安全")
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("另一个采集端管理操作正在进行，请稍后刷新状态") from exc
        if action == "capture-deployment":
            return _capture_deployment(home, root, request)
        if action == "factory-latest":
            result = _factory_latest(home, root, request)
            if request.get("include_version") and (root / "installation.json").exists():
                result["observer_version"] = _current(root)[0].get("version")
            return result
        if action == "factory-ledger":
            return _factory_ledger(home, root, request)
        if action == "mtbf-journal":
            return _mtbf_journal(home, request)
        pending = root / "state/mtbf-segments/offline-task.json"
        if action == "mtbf-boot":
            from .mtbf_boot import prepare
            info, _ = _current(root)
            if not info.get("sample_sn") or info["sample_sn"] != request.get("sn"):
                raise ValueError("离线任务与采集端 SN 不一致")
            _identity(info)
            return prepare(home, root)
        if pending.exists() and action in {"update", "uninstall", "set_sample_sn", "stop"}:
            raise ValueError("存在未取出的离线任务，请先在 MTBF 运行页取出上一段记录")
        if action in {"install", "update"}:
            return _install(root, home, request, update=action == "update")
        if action == "set_sample_sn":
            path = _sample_location(home, root, selected)
            if path is None:
                raise ValueError("请先安装采集端，再登记样品 SN")
            info = _json(path)
            current = _stored_sample_sn(info)
            if "expected_sample_sn" not in request or request["expected_sample_sn"] != current:
                raise ValueError("已登记的样品 SN 与上次读取不一致，请刷新状态后重新确认")
            sample_sn = _validate_sample_sn(request.get("sample_sn"))
            if sample_sn != current:
                _write(path, {**info, "sample_sn": sample_sn})
            return {**_status(root), "robot_id": selected, "sample_sn": sample_sn}
        if action in {"start", "stop"}:
            _owned(root)
            if action == "start":
                return _start(root)
            _stop(root, check_active=False)
            return _status(root)
        if request.get("confirm_delete") is not True:
            raise ValueError("卸载将删除本采集端程序、配置、缓存、日志和测试数据，请先确认删除")
        info = _owned(root) if root.exists() else {}
        identity = info.get("robot_id") or request.get("robot_id")
        if not identity:
            raise ValueError("卸载必须绑定机器人编号，未删除任何目录")
        if root.exists():
            if (root / "installation.json").exists():
                current, _ = _current(root)
                identity = current["robot_id"]
                _stop(root)
        legacy = _legacy(home, identity)
        if any(item["running"] for item in legacy):
            raise ValueError("旧采集端仍在运行，请先手动停止；未删除安装或测试数据")
        upload = _upload_directory(home, identity)
        targets = ([root] if root.exists() else []) + [Path(item["path"]) for item in legacy]
        if upload:
            targets.append(upload)
        # Hold each old launcher's own lock to prevent a simultaneous manual start.
        with contextlib.ExitStack() as locks:
            for item in legacy:
                old = Path(item["path"])
                launch_lock = old / "observer.lock"
                if launch_lock.is_symlink():
                    raise ValueError("旧采集端启动锁不安全，未删除")
                handle = locks.enter_context(launch_lock.open("a"))
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError("旧采集端正在使用，未删除") from exc
            if any(_legacy_running(Path(item["path"])) for item in legacy):
                raise ValueError("旧采集端刚刚启动，未删除")
            for target in targets:
                _plain_parents(target, home)
                if target == root:
                    _owned(root)
                elif target == upload:
                    if _upload_directory(home, identity) != upload:
                        raise ValueError("上传缓存归属发生变化，未删除")
                elif not any(item["path"] == str(target) for item in _legacy(home, identity)):
                    raise ValueError("旧安装归属发生变化，未删除")
                shutil.rmtree(target)
        return {"installed": False, "running": False, "root": str(root),
                "deleted_paths": [str(path) for path in targets], "delete_paths": []}


def main(request, *, _home=None):
    report = _operate(request, _home=_home)
    if request.get("action") in {"maintenance-probe", "maintenance-apply", "factory-latest", "factory-ledger", "capture-deployment", "mtbf-journal", "mtbf-boot"}:
        return report
    home = (Path(_home) if _home is not None else Path.home()).resolve(strict=True)
    identity = report.get("robot_id") or request.get("robot_id")
    legacy = _legacy(home, identity)
    identities = {item["robot_id"] for item in legacy}
    if not identity and len(identities) == 1:
        identity = identities.pop()
        report["robot_id"] = identity
    if len(legacy) == 1 and not report.get("installed") and not report.get("incomplete") and "sample_sn" not in report:
        report["sample_sn"] = _stored_sample_sn(_json(Path(legacy[0]["path"]) / "installation.json"))
    report["legacy_installations"] = legacy
    if "deleted_paths" not in report:
        paths = list(report.get("delete_paths", []))
        paths += [item["path"] for item in legacy]
        upload = _upload_directory(home, identity)
        if upload:
            paths.append(str(upload))
        report["delete_paths"] = list(dict.fromkeys(paths))
    report["managed_root"] = report["root"]
    report["deletion_paths"] = report.get("delete_paths", [])
    # A single inert coordination lock remains outside the removable installation.
    report["coordination_lock"] = str(Path(report["root"]).parent / ".rp1-collector-managed.lock")
    return report
