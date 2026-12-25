"""Prepare the managed *user* observer for a reboot during an offline MTBF task."""

import os
import subprocess

NAME = "rp1-mtbf-observer.service"
UNIT = """[Unit]
Description=RP1 read-only observer for a pending MTBF task
ConditionPathExists=%h/.local/share/rp1-collector-managed/state/mtbf-segments/offline-task.json

[Service]
Type=simple
UMask=0077
ExecStart=/usr/bin/python3 -IB %h/.local/share/rp1-collector-managed/mtbf-boot.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""
# Keep the managed process token compatible with the SSH lifecycle manager.
LAUNCH = """import json, os, re, socket
from pathlib import Path
root = Path.home()/".local/share/rp1-collector-managed"
if os.geteuid() == 0 or root.is_symlink() or root.stat().st_uid != os.getuid():
    raise SystemExit("Unexpected owner")
task = json.loads((root/"state/mtbf-segments/offline-task.json").read_text())["run"]
info = json.loads((root/"installation.json").read_text())
if not re.fullmatch("[0-9a-f]{32}", info["release"]):
    raise SystemExit("Invalid release")
if (not task["sn"] or info["robot_id"] != task["robot_id"] or info["sample_sn"] != task["sn"]
        or task["source_kind"] != "ros2"):
    raise SystemExit("Offline task binding changed")
release = root/"releases"/info["release"]
if release.resolve() != release:
    raise SystemExit("Unexpected release path")
os.chdir(release)
with socket.socket() as sock:
    if sock.connect_ex(("127.0.0.1",8891)) == 0:
        raise SystemExit(0)
token = {"pid":os.getpid(), "start_time":Path("/proc/self/stat").read_text().rsplit(")",1)[1].split()[19]}
tmp = root/("process-"+str(os.getpid())+".tmp")
with tmp.open("x") as output:
    json.dump(token, output)
tmp.replace(root/"process.json")
os.execv("/bin/bash",["bash",str(release/"start-observer.sh")])
"""


def prepare(home, root):
    uid = str(os.getuid())
    env = dict(
        os.environ,
        XDG_RUNTIME_DIR="/run/user/" + uid,
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/" + uid + "/bus",
    )

    def run(*args):
        return subprocess.run(
            args, capture_output=True, text=True, timeout=5, env=env, check=True
        ).stdout.strip()

    try:
        # Do not request elevated access or silently change the account's login policy.
        if run("loginctl", "show-user", uid, "-p", "Linger", "--value") != "yes":
            raise ValueError("机器人用户未开启 Linger，请由管理员确认开启后再开始离线记录")
        folder = home / ".config/systemd/user"
        if folder.resolve() != folder:
            raise ValueError("用户服务目录存在链接，请先核对")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path, text in ((root / "mtbf-boot.py", LAUNCH), (folder / NAME, UNIT)):
            if path.is_symlink():
                raise ValueError("离线采集启动文件存在链接")
            if path.exists():
                if path.read_text() != text:
                    raise ValueError("已有不同的用户级采集配置，未覆盖")
            else:
                with path.open("x") as file:
                    file.write(text)
                    file.flush()
                    os.fsync(file.fileno())
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", NAME)
        if run("systemctl", "--user", "is-enabled", NAME) != "enabled":
            raise ValueError("未能确认机器人用户级采集服务已启用")
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("机器人用户级开机采集检查失败，请检查 Linger 与用户服务") from error
    return {"ready": True}
