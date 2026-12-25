"""Offline release trust anchor. Never use a robot-supplied manifest as a baseline."""

import hashlib
import io
import json
import zipfile
from email.parser import BytesParser
from pathlib import Path

DIGEST = "aff986251fb3ef81b81c89f700d6e2681c66922ae879a5100de21c5fea85f560"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def verify(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 128 * 1024**2:
        raise ValueError("上位机缺少内置离线采集包")
    data = path.read_bytes()
    if sha(data) != DIGEST:
        raise ValueError("内置采集包与已审核发行摘要不一致")
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        version = manifest["version"]
        files = dict(manifest["files"])
        if (manifest["schema"], manifest["package"], manifest["machine"], manifest["python"]) != (
            1,
            "rp1-monitor-robot",
            "aarch64",
            [3, 12],
        ) or sorted(bundle.namelist()) != sorted([*files, "manifest.json"]):
            raise ValueError("采集包发行清单无效")
        site = {}
        packages = set()
        for name, digest in files.items():
            payload = bundle.read(name)
            if sha(payload) != digest:
                raise ValueError("采集包文件摘要错误")
            if not name.startswith("wheelhouse/"):
                continue
            package = Path(name).name.split("-")[0]
            if package in packages:
                raise ValueError("采集包依赖版本冲突")
            packages.add(package)
            with zipfile.ZipFile(io.BytesIO(payload)) as wheel:
                if wheel.testzip():
                    raise ValueError("采集包离线依赖损坏")
                if package == "pip":
                    continue  # bootstrap only, never installed in the managed venv
                if package == "rp1_monitor_robot":
                    meta = BytesParser().parsebytes(
                        wheel.read(f"{package}-{version}.dist-info/METADATA")
                    )
                    if meta["Version"] != version or meta["Name"] != "rp1-monitor-robot":
                        raise ValueError("采集端 wheel 与发行清单版本不同")
                for entry in wheel.infolist():
                    if not entry.is_dir() and not entry.filename.endswith(".dist-info/RECORD"):
                        site[entry.filename] = sha(wheel.read(entry))
        if (
            not {
                "pip",
                "rp1_monitor_robot",
                "pydantic",
                "pydantic_core",
                "httpx",
                "websockets",
                "fastapi",
                "uvicorn",
            }
            <= packages
        ):
            raise ValueError("采集包缺少离线依赖")
        files["manifest.json"] = sha(bundle.read("manifest.json"))
        files["start-observer.sh"] = files["scripts/start-robot.sh"]
        files["observer-fastdds-profile.xml"] = files["scripts/observer-fastdds-profile.xml"]
        return dict(
            version=version,
            digest=DIGEST,
            files=files,
            site=site,
            machine=manifest["machine"],
            python=manifest["python"],
        )


def bundled():
    return verify(Path(__file__).with_name("data") / "collector-bundle.zip")
