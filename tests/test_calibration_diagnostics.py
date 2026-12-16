"""Offline verification of build receipts; never imports a hardware SDK."""

import hashlib
import json
import subprocess

import pytest

from rp1_monitor import calibration_runtime as runtime


def test_receipt_reports_source_and_artifact_changes_together(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    root.mkdir()
    receipt = tmp_path / "build.json"
    original = {
        "schema_version": 1,
        "build_succeeded": True,
        "root": str(root),
        "python_abi": runtime.python_abi(),
        "command": runtime.COLCON_COMMAND,
        "source_sha256": {"existing.cpp": "old", "removed.cpp": "old"},
        "artifacts": {"motors_py": {"sha256": "same"}, "robot_py": {"sha256": "old"}},
    }
    receipt.write_text(json.dumps(original))
    monkeypatch.setattr(runtime, "source_fingerprint", lambda _: {"existing.cpp": "new", "added.cpp": "new"})
    monkeypatch.setattr(runtime, "artifact_inventory", lambda _: {
        "motors_py": {"sha256": "same"}, "robot_py": {"sha256": "new"},
    })

    report = runtime.verify_runtime_receipt(root, receipt)
    assert report["status"] == "needs_build"
    assert not report["hardware_ready"]
    assert "新增1项、修改1项、删除1项" in report["reasons"][0]
    assert "robot_py" in report["reasons"][1]
    assert json.loads(receipt.read_text()) == original


def test_matching_receipt_is_only_code_verification(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    root.mkdir()
    receipt = tmp_path / "build.json"
    sources = {"driver.cpp": "hash"}
    artifacts = {"motors_py": {"sha256": "hash"}}
    receipt.write_text(json.dumps({
        "schema_version": 1, "build_succeeded": True, "root": str(root),
        "python_abi": runtime.python_abi(), "command": runtime.COLCON_COMMAND,
        "source_sha256": sources, "artifacts": artifacts,
    }))
    monkeypatch.setattr(runtime, "source_fingerprint", lambda _: sources)
    monkeypatch.setattr(runtime, "artifact_inventory", lambda _: artifacts)
    assert runtime.verify_runtime_receipt(root, receipt) == {
        "status": "code_built", "hardware_ready": False, "reasons": [],
    }


def test_missing_artifact_never_passes_when_sources_changed(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    root.mkdir()
    receipt = tmp_path / "build.json"
    receipt.write_text(json.dumps({
        "schema_version": 1, "build_succeeded": True, "root": str(root),
        "python_abi": runtime.python_abi(), "command": runtime.COLCON_COMMAND,
        "source_sha256": {"driver.cpp": "old"}, "artifacts": {},
    }))
    monkeypatch.setattr(runtime, "source_fingerprint", lambda _: {"driver.cpp": "new"})

    def missing(_):
        raise FileNotFoundError("robot_py")

    monkeypatch.setattr(runtime, "artifact_inventory", missing)
    result = runtime.verify_runtime_receipt(root, receipt)
    assert result["status"] == "needs_build"
    assert len(result["reasons"]) == 2
    assert "robot_py" in result["reasons"][1]


@pytest.fixture
def unpacked_deploy(tmp_path):
    root = tmp_path / "deploy"
    for package in ("motors", "imu", "inference"):
        folder = root / "src" / package
        folder.mkdir(parents=True)
        (folder / "CMakeLists.txt").write_bytes(b"# offline\r\n")
    return root


def test_zip_without_git_tracks_sources_and_binary_bytes(unpacked_deploy, tmp_path):
    root = unpacked_deploy
    script = root / "test.py"
    script.write_bytes(b"pass\r\n")
    archive = root / "lib.a"
    archive.write_bytes(b"\0\r\n")
    (root / "build").mkdir()
    (root / "build/generated.py").write_text("pass")
    sources = runtime.source_fingerprint(root)
    assert len(sources) == 5
    assert sources["test.py"] == hashlib.sha256(script.read_bytes()).hexdigest()
    assert sources["lib.a"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    for path in runtime._artifact_paths(root).values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0\r\n")
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps({
        "schema_version": 1, "build_succeeded": True, "root": str(root),
        "python_abi": runtime.python_abi(), "command": runtime.COLCON_COMMAND,
        "source_sha256": sources, "artifacts": runtime.artifact_inventory(root),
    }))
    assert runtime.verify_runtime_receipt(root, receipt)["status"] == "code_built"
    for path in (script, archive, runtime._artifact_paths(root)["motors_py"]):
        saved = path.read_bytes()
        path.write_bytes(saved.replace(b"\r\n", b"\n"))
        assert runtime.verify_runtime_receipt(root, receipt)["status"] == "needs_build"
        path.write_bytes(saved)
    (root / "src/imu/CMakeLists.txt").unlink()
    with pytest.raises(ValueError, match="缺少"):
        runtime.source_fingerprint(root)


@pytest.mark.parametrize("entry", ["linked.cpp", "linked_dir", "install", "src/.git", ".gitmodules"])
def test_zip_refuses_links_and_unverified_repositories(unpacked_deploy, entry):
    root = unpacked_deploy
    if entry.startswith("linked") or entry == "install":
        (root / entry).symlink_to(root / "src/imu/CMakeLists.txt" if entry == "linked.cpp" else root)
    else:
        (root / entry).write_text("unverified")
    with pytest.raises(ValueError):
        runtime.source_fingerprint(root)


def test_broken_git_is_not_treated_as_an_archive(unpacked_deploy):
    (unpacked_deploy / ".git").write_text("gitdir: missing\n")
    with pytest.raises(subprocess.CalledProcessError):
        runtime.source_fingerprint(unpacked_deploy)


def test_unpacked_modules_must_include_build_inputs(unpacked_deploy):
    root = unpacked_deploy
    (root / ".gitmodules").write_bytes(
        b'[submodule "src/inference"]\r\n\tpath = src/inference\r\n'
        b'[submodule "src/camera"]\r\n\tpath = src/camera\r\n'
    )
    (root / "src/inference/.gitmodules").write_bytes(
        b'[submodule "cnpy"]\r\n\tpath = thirdparty/cnpy\r\n'
    )
    with pytest.raises(ValueError, match="cnpy"):
        runtime.source_fingerprint(root)
    dependency = "src/inference/thirdparty/cnpy/CMakeLists.txt"
    (root / dependency).parent.mkdir(parents=True)
    (root / dependency).write_bytes(b"# offline\r\n")
    assert dependency in runtime.source_fingerprint(root)


def test_git_still_uses_index_and_ignore_rules(unpacked_deploy):
    root = unpacked_deploy
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "src"], check=True)
    (root / ".gitignore").write_text("ignored.py\n")
    (root / "ignored.py").write_text("pass\n")
    (root / "new.py").write_bytes(b"pass\r\n")
    sources = runtime.source_fingerprint(root)
    assert "ignored.py" not in sources
    assert "src/inference/CMakeLists.txt" in sources
    assert sources["new.py"] == hashlib.sha256(b"pass\r\n").hexdigest()
