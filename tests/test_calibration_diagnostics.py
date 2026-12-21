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


def test_merged_install_requires_package_evidence(tmp_path, monkeypatch):
    from rp1_monitor import rp24
    from rp1_monitor.factory_deploy_revision import validate, describe
    monkeypatch.setattr(runtime, "_MERGED_ROOT", tmp_path)
    root = tmp_path / "install"
    (root / "share/roboparty_inference").mkdir(parents=True)
    assert rp24.inference_prefix(tmp_path) == root
    paths = runtime._artifact_paths(tmp_path)
    assert all(path.is_relative_to(root / "lib") for path in paths.values())
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"simulated")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(dict(bundle_version="20261203+ci.26-1", arch="arm64", ros_distro="jazzy")))
    files = [*paths.values(), manifest]
    verification = b""

    def fake(args, **kwargs):
        if "--control-show" in args:
            data = "\n".join("a"*32 + "  " + str(p)[1:] for p in files)
        elif "-W" in args:
            data = "install ok installed 20261203+ci.26-1 arm64"
        else:
            assert "--verify" in args
            data = verification
        return subprocess.CompletedProcess(args, 0, data, b"")

    monkeypatch.setattr(subprocess, "run", fake)
    result = runtime.verify_runtime_receipt(tmp_path)
    assert result["status"] == "code_built" and result["hardware_ready"] is False
    verification = b"changed"
    assert runtime.verify_runtime_receipt(tmp_path)["status"] == "needs_build"
    verification = b""
    files.pop()
    assert runtime.verify_runtime_receipt(tmp_path)["status"] == "needs_build"
    with pytest.raises(ValueError, match="合并安装"):
        runtime._build_runtime(tmp_path)
    (root / "roboparty_inference").mkdir()
    with pytest.raises(ValueError, match="冲突"):
        rp24.inference_prefix(tmp_path)
    value = dict(source="deb", commit_id=None, config_sha256={"rp1": "a"*64},
                 version="20261203+ci.26-1", architecture="arm64")
    assert "待复核" in describe(validate(value))
    with pytest.raises(ValueError):
        validate(dict(value, commit_id="a"*40))


@pytest.fixture
def terminal_build(unpacked_deploy, tmp_path, monkeypatch):
    root = unpacked_deploy
    monkeypatch.setattr(runtime, "check_processes", lambda: None)
    for name in ("_build_runtime", "_publish_receipt", "prepare_runtime"):
        monkeypatch.setattr(runtime, name, lambda *_a, **_k: pytest.fail("unexpected build or write"))
    latest = root / "log/latest_build"
    events = root / "log/build_simulated/events.log"
    events.parent.mkdir(parents=True)
    latest.symlink_to(events.parent.name)
    paths = runtime._artifact_paths(root)
    for package, name in runtime.BUILD_PACKAGES.items():
        build, install = root / "build" / package, root / "install" / package
        build.mkdir(parents=True)
        install.mkdir(parents=True)
        (build / "colcon_build.rc").write_text("0")
        cache = [f"CMAKE_HOME_DIRECTORY:INTERNAL={root / 'src' / name}", f"CMAKE_INSTALL_PREFIX:PATH={install}"]
        if name == "inference":
            for dep in ("roboparty_motors", "roboparty_imu"):
                cache.append(f"{dep}_DIR:PATH={root / 'install' / dep}")
        (build / "CMakeCache.txt").write_text("\n".join(cache))
        artifacts = [path for path in paths.values() if path.is_relative_to(install)]
        (build / "install_manifest.txt").write_text("\n".join(map(str, artifacts)))
        for artifact in artifacts:
            artifact.parent.mkdir(parents=True, exist_ok=True)
            (build / artifact.name).write_bytes(b"simulated")
            artifact.write_bytes(b"simulated")
    (root / "install/.colcon_install_layout").write_text("isolated")
    events.write_text("".join(
        f"[1] ({pkg}) JobEnded: {{'identifier': '{pkg}', 'rc': 0}}\n" for pkg in runtime.BUILD_PACKAGES
    ) + "[2] (-) EventReactorShutdown: {}\n")
    return root, tmp_path / "runtime-build.json", events


def test_missing_receipt_reuses_only_complete_unchanged_build(terminal_build):
    from rp1_monitor.motor_control_runtime import verify_control_build
    root, receipt, events = terminal_build
    sources, artifacts, log = verify_control_build(root, receipt)
    assert len(sources) == len(artifacts) == 3 and root / log == events
    assert not receipt.exists()
    events.write_text(events.read_text().replace("'rc': 0", "'rc': 1"))
    with pytest.raises(ValueError, match="失败"):
        verify_control_build(root, receipt)
    assert not receipt.exists()


def test_invalid_receipt_or_mixed_tree_never_falls_back(terminal_build):
    from rp1_monitor.motor_control_runtime import verify_control_build
    root, receipt, _ = terminal_build
    receipt.write_text("{}")
    with pytest.raises(ValueError, match="构建记录核验失败"):
        verify_control_build(root, receipt)
    assert receipt.read_text() == "{}"
    receipt.unlink()
    receipt.symlink_to("absent")
    with pytest.raises(ValueError, match="路径无效"):
        verify_control_build(root, receipt)
    receipt.unlink()
    (root / "install/share/roboparty_inference").mkdir(parents=True)
    with pytest.raises(ValueError, match="布局冲突"):
        verify_control_build(root, receipt)


def test_terminal_build_unstable_or_incomplete(terminal_build, monkeypatch):
    from rp1_monitor.motor_control_runtime import verify_control_build
    root, receipt, _ = terminal_build
    original = runtime.artifact_inventory
    inventory = iter([original(root), {}])
    with monkeypatch.context() as changed:
        changed.setattr(runtime, "artifact_inventory", lambda _: next(inventory))
        with pytest.raises(ValueError, match="发生变化"):
            verify_control_build(root, receipt)
    runtime._artifact_paths(root)["robot_py"].unlink()
    with pytest.raises(ValueError, match="robot_py"):
        verify_control_build(root, receipt)
    assert not receipt.exists()
