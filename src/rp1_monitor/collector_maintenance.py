"""Fixed SSH operations. Standard library only, executed in memory on the robot."""

import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import collector_runtime as rt

CLOSED = {"sealed", "interrupted"}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def binding(home, root, enrollment):
    os_id, hw = rt._fingerprints()
    if not os_id or not hw:
        raise ValueError("主控硬件或系统指纹缺失，禁止自动维护")
    machine = hashlib.sha256((os_id + hw).encode()).hexdigest()
    directory = rt._results_directory(home)
    header_file = rt._plain_parents(directory / "identity.json", home)
    header = None
    if header_file.exists():
        header = rt._ledger_header(directory, rt._json(header_file).get("robot_id"))
        if (header.get("os_instance_id"), header.get("hw_fingerprint")) != (os_id, hw):
            raise ValueError("主控或系统指纹与测试档案不一致，请先核对身份")
    info = release = None
    owner = rt._owned(root) if root.exists() else {}
    if owner.get("machine", machine) != machine:
        raise ValueError("主控或系统指纹与首次安装不一致，请核对实机")
    for name in (
        "installation.json",
        "process.json",
        "releases",
        "state",
        "observer.log",
        "installation.log",
    ):
        rt._plain_parents(root / name, home)
    if (root / "installation.json").exists():
        info, release = rt._current(root)
        robot = info["robot_id"]
        sn = rt._stored_sample_sn(info)
        if robot != owner.get("robot_id"):
            raise ValueError("采集端目录归属与安装登记冲突")
    else:
        if rt._legacy(home):
            raise ValueError("发现非受管旧安装，请先核对原安装和记录")
        if root.exists() and (
            set(p.name for p in root.iterdir()) - {rt.MARKER, "releases", "installation.log"}
            or any((root / "releases").glob("*"))
        ):
            raise ValueError("缺少安装指针且有未归类文件，无法确认原版本及配置")
        if header:
            robot, sn = header["robot_id"], header["sn"]
        elif enrollment and enrollment.get("machine") == machine:
            robot, sn = enrollment["robot_id"], rt._validate_sample_sn(enrollment["sn"])
        else:
            if rt._port_open():
                raise ValueError("8891 被非受管服务占用，未安装")
            return (
                {"machine": machine, "plan": "enroll", "robot_id": owner.get("robot_id")},
                None,
                None,
            )
        if owner and robot != owner.get("robot_id"):
            raise ValueError("首次安装编号与受管目录冲突")
    if not isinstance(robot, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", robot):
        raise ValueError("受管机器人编号无效")
    if header and (header["robot_id"], header["sn"]) != (robot, sn):
        if (not isinstance(header["robot_id"], str) or not header["robot_id"].isprintable()
                or not header["sn"].isprintable()):
            raise ValueError("测试档案身份格式无效，请先核对原件")
        return dict(
            plan="identity_conflict", healthy=False, machine=machine, robot_id=robot, sn=sn,
            archive_robot_id=header["robot_id"], archive_sn=header["sn"],
            proof=hashlib.sha256(rt._latest_bytes([machine, header, info])).hexdigest(),
        ), info, release
    return dict(machine=machine, robot_id=robot, sn=sn), info, release


def installed(release, expected):
    """Check the actual imported software without executing a damaged interpreter."""
    site = rt._plain_parents(release / ".venv/lib/python3.12/site-packages", release)
    versions = set()
    for meta in site.glob("rp1_monitor_robot-*.dist-info/METADATA"):
        rt._plain_parents(meta, release)
        match = re.search(rb"(?m)^Version: ([^\r\n]+)", meta.read_bytes())
        if match:
            versions.add(match[1].decode())
    module = rt._plain_parents(site / "rp1_robot/__init__.py", release)
    if module.is_file():
        match = re.search(rb"""(?m)^__version__\s*=\s*['"]([^'"]+)""", module.read_bytes())
        if match:
            versions.add(match[1].decode())
    for version in versions:
        rt._observer_version(version)
    damaged = []
    for directory, mapping in ((release, expected["files"]), (site, expected["site"])):
        for name, sha in mapping.items():
            path = rt._plain_parents(directory / name, release)
            if not path.is_file() or path.stat().st_size > 128 * 1024**2 or digest(path) != sha:
                damaged.append(name)
    # Unexpected importable files are not part of any trusted wheel.
    for path in site.rglob("*"):
        if (path.suffix in {".py", ".so", ".pth", ".pyc"} or path.is_symlink()) and (
            path.is_symlink()
            or "__pycache__" not in path.parts
            and path.relative_to(site).as_posix() not in expected["site"]
        ):
            damaged.append(path.name)
    if any(p.suffix in {".py", ".pyc", ".so"} or p.name == "rp1_robot" for p in release.iterdir()):
        damaged.append("发行目录包含未审核的程序")
    python = rt._plain_parents(release / ".venv/bin/python", release)
    if (
        not python.is_file()
        or not os.access(python, os.X_OK)
        or digest(python) != digest(Path(sys.executable))
    ):
        damaged.append("venv Python")
    venv = rt._plain_parents(release / ".venv/pyvenv.cfg", release)
    if not venv.is_file() or "include-system-site-packages = true" not in venv.read_text():
        damaged.append("pyvenv.cfg")
    return versions, damaged


def environment(release, robot, expected):
    if (
        platform.machine() != expected["machine"]
        or list(sys.version_info[:2]) != expected["python"]
    ):
        raise ValueError("机器人架构或 Python 与内置包不匹配，需 ARM64 / Python 3.12")
    setup = "/opt/ros/jazzy/setup.bash"
    if release:
        config = rt._json(release / "observer-config.json")
        if (
            config.get("robot_id") != robot
            or rt._json(release / "profile.json").get("robot_id") != robot
            or set(config) - rt.CONFIG_KEYS
            or not all(isinstance(v, str) for v in config.values())
        ):
            raise ValueError("机器人配置身份或字段异常，已保留原配置")
        setup = config["ros_setup"]
        if (
            not (release / "state").is_dir()
            or (release / "state").resolve() != release.parents[1] / "state"
        ):
            raise ValueError("采集端运行数据路径异常，禁止自动切换")
    if (
        setup not in {"/opt/ros/jazzy/setup.bash", "/opt/ros/humble/setup.bash"}
        or not Path(setup).is_file()
    ):
        raise ValueError("缺少受支持的 ROS 环境，未修改系统依赖")


def disk_idle(root, robot):
    """A stopped service cannot answer HTTP. Read only persisted segment metadata."""
    for name in ("factory-segments", "mtbf-segments"):
        base = rt._plain_parents(root / "state" / name, root)
        if not base.exists():
            continue
        lock = rt._plain_parents(base / ".recorder.lock", root)
        if lock.exists():
            with lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        for folder in base.iterdir():
            if folder.is_symlink():
                raise ValueError("记录目录含未确认的链接")
            if not folder.is_dir():
                continue
            db = rt._plain_parents(folder / "segment.sqlite", root)
            if not db.exists() and not re.fullmatch("[a-f0-9-]{36}", folder.name):
                continue
            if not db.is_file() or any(Path(str(db) + s).exists() for s in ("-wal", "-journal")):
                raise ValueError("记录库不完整或未封存，无法确认空闲")
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
                row = con.execute("SELECT value FROM metadata WHERE key='segment'").fetchone()
            item = json.loads(row[0]) if row else {}
            if (
                item.get("state") not in CLOSED
                or item.get("robot_id") != robot
                or item.get("source_kind") != "ros2"
                or item.get("segment_id") != folder.name
            ):
                raise ValueError("历史记录仍活动或身份未确认，请核对测试状态")


def live_idle(robot):
    for endpoint in ("factory/segments", "mtbf/runs"):
        listing = rt._api("/api/v1/" + endpoint)
        if (
            listing.get("active_segment_id", "unknown") is not None
            or not isinstance(listing.get("segments"), list)
            or listing.get("fault", True)
            or listing.get("unavailable_segment_ids")
            or listing.get("offline_task")
            or listing.get("offline_error")
            or listing.get("journal_error")
            or any(
                not isinstance(item, dict)
                or item.get("state") not in CLOSED
                or item.get("robot_id") != robot
                or item.get("source_kind") != "ros2"
                for item in listing["segments"]
            )
        ):
            raise ValueError("整机或 MTBF 测试活动中，或记录状态无法确认")
    board = rt._api("/api/v1/board-diagnostics")
    if (
        (board.get("robot_id"), board.get("source_kind")) != (robot, "ros2")
        or "job" not in board
        or board["job"] is not None
        and board["job"].get("state") not in {"completed", "error"}
    ):
        raise ValueError("板端自检尚未结束或身份无法确认")


def owned_process(release, token, robot):
    # _process already matched uid, cwd and kernel starttime. Require the actual
    # managed interpreter and agent invocation, not just an arbitrary matching arg.
    proc = Path("/proc") / str(token["pid"])
    args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    executable = release / ".venv/bin/python"
    if (
        args[:5] != [os.fsencode(executable), b"-B", b"-m", b"rp1_robot", b"agent"]
        or not os.path.samefile(proc / "exe", executable)
        or b"--robot-id" not in args
        or args[args.index(b"--robot-id") + 1 :][:1] != [robot.encode()]
    ):
        raise ValueError("进程并非绑定机器人的受管采集实例")


def protocol(robot):
    for path in ("/api/v1/state", "/api/v1/doctor"):
        try:
            frame = rt._api(path)
        except (ValueError, OSError):
            return False
        if path.endswith("doctor"):
            frame = frame.get("snapshot")
        if not isinstance(frame, dict) or not frame.get("robot_id"):
            return False
        if (frame["robot_id"], frame.get("source_kind")) != (robot, "ros2"):
            raise ValueError("8891 实际身份与受管身份不一致")
        if (
            frame.get("upload", {}).get("stage") != "robot_buffer"
            or not frame.get("stream_id")
            or not frame.get("sampled_at")
            or not isinstance(frame.get("catalog"), list)
            or not all(
                isinstance(frame.get(k), dict) for k in ("values", "ages_ms", "topic_ages_ms")
            )
        ):
            return False
    return True


def check_review(home, root, request):
    """Run again inside the collector management lock, including on the final write."""
    report, info, release = binding(home, root, None)
    robot = request["robot_id"]
    if (report.get("plan") != "identity_conflict" or report["proof"] != request["identity_proof"]
            or report["robot_id"] != robot or report["archive_robot_id"] != robot
            or {report["sn"], report["archive_sn"]} != {request["sn"], request["source_sn"]}):
        raise ValueError("核对期间身份已变化，请重新连接")
    token = rt._process(root)
    if not token or not rt._port_open() or not rt._owns_listener(token["pid"]):
        raise ValueError("无法确认受管进程，请先在机器人采集端管理中核对运行状态")
    owned_process(release, token, robot)
    if rt._plain_parents(root / "state/mtbf-segments/offline-task.json", root).exists() or not protocol(robot):
        raise ValueError("存在离线任务或无法确认采集端身份")
    live_idle(robot)
    return info


def inspect(home, root, request):
    report, info, release = binding(home, root, request.get("enrollment"))
    if report.get("plan") in {"enroll", "identity_conflict"}:
        return report
    robot = report["robot_id"]
    expected = request["release"]
    if request.get("robot_id", robot) != robot:
        raise ValueError("所选机器人已经变化")
    token = rt._process(root)
    listening = rt._port_open()
    if listening and (not token or not rt._owns_listener(token["pid"])):
        raise ValueError("8891 端口不属于受管进程，禁止接管")
    if token:
        owned_process(release, token, robot)
    if not token and root.exists() and rt._legacy_running(root):
        raise ValueError("发现未登记的采集进程，禁止启动第二份")
    report.update(
        process=token,
        version=info and info["version"],
        release=release and release.name,
        bundle_sha256=info and info.get("bundle_sha256"),
        healthy=False,
        plan="defer",
    )
    try:
        if token:
            if not listening:
                raise ValueError("进程存在但未监听，无法确认测试状态")
            report["healthy"] = protocol(robot)
        if not report["sn"]:
            raise ValueError("缺少样品 SN，需先核对身份")
        target = rt._observer_version(expected["version"])
        if info and rt._observer_version(info["version"]) > target:
            return dict(report, plan="newer", reason="保留更新的采集端，禁止自动降级")
        if rt._plain_parents(root / "state/mtbf-segments/offline-task.json", root).exists():
            raise ValueError("离线 MTBF 任务尚未取出")
        if token:
            live_idle(robot)
        environment(release, robot, expected)
        plan, reason = "install", "首次安装"
        if info:
            versions, damaged = installed(release, expected)
            if any(rt._observer_version(v) > target for v in versions):
                return dict(report, plan="newer", reason="实际程序版本更高，禁止自动降级")
            if info["version"] != expected["version"]:
                plan, reason = "update", "已有版本较旧"
            elif (
                info.get("bundle_sha256") != expected["digest"]
                or damaged
                or versions != {info["version"]}
            ):
                plan, reason = "repair", "发行摘要、程序或依赖不一致 " + ", ".join(damaged[:3])
            elif not token:
                plan, reason = "start", "受管程序已停止"
            elif not report["healthy"]:
                plan, reason = "restart", "采集接口不兼容或通信异常"
            else:
                actual = rt._collector_affinity(token)
                if rt._process(root) != token:
                    raise ValueError("读取 CPU 期间采集进程已变化，等待重新核对")
                current = ",".join(map(str, actual)) if actual else "未取得"
                if actual != list(rt.COLLECTOR_CPUS):
                    required = ",".join(map(str, rt.COLLECTOR_CPUS))
                    raise ValueError(f"采集进程允许 CPU 实测 {current}，要求 {required}，保留现有进程")
                return dict(report, plan="healthy",
                            reason=f"已匹配内置采集包 · 采集进程允许 CPU {current} · 通信正常")
        # A maintenance action must prove it can launch BEFORE stopping an existing process.
        rt._check_launch()
        if any(item["running"] for item in rt._legacy(home)):
            raise ValueError("检测到运行中的旧安装")
        if not token:
            disk_idle(root, robot)
        if plan in {"install", "repair", "update"} and shutil.disk_usage(home).free < 768 * 1024**2:
            raise ValueError("机器人磁盘空间不足，保留采集所需空间")
        report.update(plan=plan, reason=reason)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__} {exc}"
        report.update(plan="defer", reason=f"暂缓维护，{reason}"[:300])
    return report


def apply(home, root, request, before):
    plan = before["plan"]
    previous = rt._json(root / "installation.json") if before["version"] else None
    package = plan in {"install", "update", "repair"}
    if package:
        if request.get("bundle_sha256") != request["release"]["digest"] or not rt._upload_directory(
            home, before["robot_id"]
        ):
            raise ValueError("离线包摘要或上传目录归属不一致")
        _, manifest = rt._bundle(home, request)
        if manifest["version"] != request["release"]["version"]:
            raise ValueError("离线包目标版本不一致")
    if inspect(home, root, request) != before:
        raise ValueError("维护前身份、进程或测试状态已变化")
    if before["process"]:
        if rt._process(root) != before["process"] or not rt._owns_listener(
            before["process"]["pid"]
        ):
            raise ValueError("停止前进程归属已变化")
        # Recheck after hashing and immediately before signalling. /state may be broken.
        live_idle(before["robot_id"])
        if rt._plain_parents(root / "state/mtbf-segments/offline-task.json", root).exists():
            raise ValueError("离线 MTBF 任务已经变化")
        rt._stop(root, check_active=False, graceful_only=True)
    try:
        if package:
            install = dict(request)
            if not previous:
                install["sample_sn"] = before["sn"]
                install["bound_machine"] = before["machine"]
            rt._install(
                root, home, install, update=bool(previous), resume=not previous and root.exists()
            )
        info, release = rt._current(root)
        versions, damaged = installed(release, request["release"])
        if (
            damaged
            or versions != {request["release"]["version"]}
            or info["version"] not in versions
            or info["robot_id"] != before["robot_id"]
            or info.get("sample_sn") != before["sn"]
            or info.get("bundle_sha256") != request["release"]["digest"]
        ):
            raise ValueError("启动前程序、依赖或身份回读失败")
        rt._start(root, automatic=True)
        after = inspect(home, root, request)
        if after["plan"] != "healthy" or after["machine"] != before["machine"]:
            raise ValueError("启动后未验证通信或身份，保留现场等待复查")
        return dict(after, completed=plan)
    except Exception as error:
        if previous and package and not rt._process(root) and not rt._port_open():
            rt._write(root / "installation.json", previous)
            # Never execute a known damaged program as rollback.
            if plan == "update" and before["process"] and before["healthy"]:
                rt._start(root, automatic=True)
            raise ValueError("切换失败，已恢复旧安装指针：" + str(error)) from error
        raise


def maintain(home, root, request):
    if request["action"] == "maintenance-probe":
        return inspect(home, root, request)
    before = request.get("before")
    if not before or before.get("plan") not in {"install", "update", "repair", "start", "restart"}:
        raise ValueError("无可执行维护计划")
    if not request.get("robot_id") or inspect(home, root, request) != before:
        raise ValueError("采集端状态已改变，重新检查")
    root.parent.mkdir(parents=True, exist_ok=True)
    lock = rt._plain_parents(root.parent / ".rp1-collector-managed.lock", home)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return apply(home, root, request, before)
