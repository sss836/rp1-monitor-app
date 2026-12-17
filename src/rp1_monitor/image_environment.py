"""Read-only, bounded file inventory shared with the managed collector. No ROS or device I/O."""

import hashlib
import os
import platform
import re
import stat
import sys
from pathlib import Path


def release_version(raw):
    match = re.fullmatch(r"(?:[0-9]+\.[0-9]+\.[0-9]+-trunk-)?([0-9]+\.[0-9]+\.[0-9]+)",
                         raw.strip()) if isinstance(raw, str) else None
    return match.group(1) if match else None


def _read(file, scope, limit=262144):
    try:
        resolved = file.resolve(strict=True)
        if not resolved.is_relative_to(scope) or not resolved.is_file():
            return b""
        with open(resolved, "rb", opener=lambda path, flags: os.open(
                path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return b""
            data = stream.read(limit + 1)
            return data if len(data) <= limit else b""
    except (OSError, RuntimeError):
        # Missing, unreadable and looping paths are all unavailable evidence.
        return b""


def release(path):
    fields, repeated = {}, set()
    for line in _read(path, path.parent, 32768).decode(errors="replace").splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in ("BOARD", "VERSION", "REVISION", "VENDOR", "IMAGE_UUID", "BUILD_REPOSITORY_COMMIT"):
            continue
        value = value.strip().strip("\"'")
        if key in fields:
            repeated.add(key)
        fields[key] = value if re.fullmatch(r"[A-Za-z0-9_.+-]{1,100}", value) else ""
    if repeated:
        fields["duplicate"] = sorted(repeated)
    return fields


def identity(system=Path("/")):
    return {"image": release(system / "etc/armbian-image-release"),
            "runtime": release(system / "etc/armbian-release")}


def observe(home=None, system=Path("/")):
    root = (home or Path.home()) / "roboparty_deploy"
    install = root / "install"
    isolated = install / "roboparty_inference"
    merged = install / "share/roboparty_inference"
    marker = _read(install / ".colcon_install_layout", root, 64).strip()
    layout = "missing"
    if isolated.is_dir() and not merged.exists() and marker in (b"", b"isolated"):
        layout = "isolated"
    elif merged.is_dir() and not isolated.exists() and marker in (b"", b"merged"):
        layout = "merged"
    elif isolated.exists() or merged.exists() or marker:
        layout = "conflict"
    prefix = isolated if layout == "isolated" else install
    opt = system / "opt/roboparty"

    def digest(path, scope=root):
        data = _read(path, scope)
        return hashlib.sha256(data).hexdigest() if data else ""

    models = {}
    for dof, name in (("24", "rp1_24dof"), ("28", "rp1")):
        rel = Path("robots") / name / "robot.yaml"
        shared = Path("share/roboparty_inference") / rel
        models[dof] = {
            "robot": digest(root / "src/inference" / rel),
            "installed": digest(prefix / shared) if layout in ("isolated", "merged") else "",
            "zero": digest(root / "scripts/config" / f"set_zero_{name}.yaml"),
            "opt": digest(opt / shared, opt),
        }
    net = system / "sys/class/net"
    can = [name for name in ("can0", "can1", "can2", "can3", "can_hipnuc") if (net / name).is_dir()]
    tools = {"tui": opt / "lib/robopi-tui/loader/plugin_executor.py",
             "light": system / "usr/bin/robopi-ws2812", "ros": system / "opt/ros/jazzy/setup.bash",
             "read_hand": opt / "bin/rphand_read_state", "wave_hand": opt / "bin/rphand_wave_demo",
             "inference": prefix / "lib/roboparty_inference/inference_node",
             "setup": install / "setup.bash"}
    return {**identity(system), "layout": layout, "models": models, "can": can,
            "interface": digest(root / "src/inference/src/robot_interface.cpp"),
            "machine": platform.machine(), "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "tools": [k for k, path in tools.items() if path.is_file() and os.access(
                path, os.R_OK if k in ("tui", "ros", "setup") else os.X_OK)]}
