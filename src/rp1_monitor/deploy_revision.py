"""Read-only deployment inspection on a robot, or prepare a manifest in a PC checkout."""
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

MARKER = "RP1-DEPLOY-REVISION.json"
OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
MAX_MANIFEST = 8 * 1024 * 1024


def git(root, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), *args],
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45,
    )


def checkout(root):
    if Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve() != root.resolve():
        raise ValueError("所选目录不是部署仓库根目录")
    commit = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if not OID.fullmatch(commit):
        raise ValueError("部署仓库提交号无效")
    changes = git(root, "status", "--porcelain=v1", "-z", "--ignore-submodules=none", "--untracked-files=normal")
    dirty = any(x and x != b"?? " + MARKER.encode() for x in changes.split(b"\0"))
    return {"commit_id": commit, "source": "git_dirty" if dirty else "git"}


def tracked_blob(root, name, mode, expected):
    path = root / name
    if (not name or Path(name).is_absolute() or any(p in ("..", ".git") for p in Path(name).parts)
            or path.parent.resolve() != path.parent or not OID.fullmatch(expected)):
        raise ValueError("版本清单含无效路径或摘要")
    info = path.lstat()
    digest = hashlib.new("sha1" if len(expected) == 40 else "sha256")
    if mode == "120000" and stat.S_ISLNK(info.st_mode):
        data = os.fsencode(os.readlink(path))
        digest.update(b"blob %d\0" % len(data) + data)
    elif stat.S_ISREG(info.st_mode) and mode == ("100755" if info.st_mode & stat.S_IXUSR else "100644"):
        digest.update(b"blob %d\0" % info.st_size)
        with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            for data in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(data)
    else:
        return False
    return digest.hexdigest() == expected


def write_manifest(directory):
    root = Path(directory).resolve(strict=True)
    revision = checkout(root)
    if revision["source"] != "git" or any(
        line[:1] != b" " for line in git(root, "submodule", "status", "--recursive").splitlines()
    ):
        raise ValueError("请先确认工作区干净，且全部子模块已检出到指定提交")
    files = {}
    for entry in git(root, "ls-files", "--stage", "--recurse-submodules", "-z").split(b"\0"):
        if entry:
            header, name = os.fsdecode(entry).split("\t", 1)
            mode, blob, stage = header.split()
            if stage != "0" or name == MARKER or not tracked_blob(root, name, mode, blob):
                raise ValueError("跟踪文件与 Git 内容不一致，请核对源码后生成清单")
            files[name] = [mode, blob]
    if not files or checkout(root) != revision:
        raise ValueError("仓库为空或生成期间提交发生变化")
    data = json.dumps(dict(schema=1, commit_id=revision["commit_id"], files=files), ensure_ascii=True).encode()
    if len(data) > MAX_MANIFEST:
        raise ValueError("版本清单超过大小限制")
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, root / MARKER)
        finally:
            Path(stream.name).unlink(missing_ok=True)
    return revision["commit_id"]


def extra_source_files(root, files):
    # Colcon build products are outside the tracked-source comparison.
    for directory, children, names in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        parent = Path(directory)
        skip = {".git"}
        if parent == root:
            skip.update(("build", "install", "log"))
        for name in list(children):
            path = parent / name
            if name in skip:
                children.remove(name)
            elif path.is_symlink():
                children.remove(name)
                names.append(name)
        for name in names:
            rel = str((parent / name).relative_to(root))
            if name != ".git" and rel != MARKER and rel not in files:
                return True
    return False


def _raise_walk_error(error):
    raise error


def deb_observation(root):
    if root != Path("/home/robo/roboparty_deploy") or not (root / "install/share/roboparty_inference").is_dir():
        return {"commit_id": None, "source": "missing"}
    result = subprocess.run(
        ["/usr/bin/dpkg-query", "-W", "-f=${Status}\\t${Version}\\t${Architecture}", "roboparty-deploy"],
        capture_output=True, text=True, timeout=8, check=False)
    fields = result.stdout.strip().split("\t")
    if result.returncode or len(fields) != 3 or fields[0] != "install ok installed":
        return {"commit_id": None, "source": "missing"}
    digests = {}
    for model in ("rp1_24dof", "rp1"):
        path = root / "install/share/roboparty_inference/robots" / model / "robot.yaml"
        if path.is_file() and path.resolve().is_relative_to(root) and path.stat().st_size <= 262144:
            digests[model] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"commit_id": None, "source": "deb", "version": fields[1], "architecture": fields[2],
            "config_sha256": digests}


def inspect(directory):
    root = Path(directory)
    if root.is_symlink() or not root.is_dir():
        return {"commit_id": None, "source": "missing"}
    if os.path.lexists(root / ".git"):
        try:
            return checkout(root)
        except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
            if not (root / MARKER).exists():
                return {"commit_id": None, "source": "missing"}
    marker = root / MARKER
    if not os.path.lexists(marker):
        return deb_observation(root)
    try:
        if not stat.S_ISREG(marker.lstat().st_mode):
            raise ValueError("无效清单")
        with open(marker, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            data = stream.read(MAX_MANIFEST + 1)
        if len(data) > MAX_MANIFEST:
            raise ValueError("清单过大")
        manifest = json.loads(data)
        files = manifest["files"]
        if (manifest["schema"] != 1 or not OID.fullmatch(manifest["commit_id"]) or not isinstance(files, dict)
                or not files or extra_source_files(root, files) or not all(tracked_blob(root, name, *entry) for name, entry in files.items())):
            raise ValueError("跟踪文件与清单不符")
        return {"commit_id": manifest["commit_id"], "source": "scp_manifest"}
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        return {"commit_id": None, "source": "mismatch"}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="在电脑 Git 检出生成随 SCP 一起复制的部署版本清单")
    parser.add_argument("checkout", type=Path)
    print(write_manifest(parser.parse_args().checkout))
