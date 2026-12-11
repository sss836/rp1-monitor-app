import json
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from rp1_monitor import deploy_revision as deploy
from rp1_monitor import factory_deploy_revision as revision
from rp1_monitor import ledger_sync as ledger
from rp1_monitor.factory_result_summary import build_result_csv, export_result_summary
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.factory_trace_upload import validate_trace


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def test_git_and_copied_source(tmp_path):
    root = tmp_path / "pc"
    root.mkdir()
    git(root, "init", "-q")
    (root / "control.py").write_text("value = 1\n")
    (root / ".defaults").write_text("default\n")
    (root / "linked").symlink_to("control.py")
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "example")
    sha = git(root, "rev-parse", "HEAD")
    assert deploy.inspect(root) == {"source": "git", "commit_id": sha}
    assert deploy.write_manifest(root) == sha
    copied = tmp_path / "robot"
    shutil.copytree(root, copied, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    assert deploy.inspect(copied) == {"source": "scp_manifest", "commit_id": sha}
    (copied / "new.py").touch()
    assert deploy.inspect(copied) == {"source": "mismatch", "commit_id": None}
    (copied / "new.py").unlink()
    (copied / "control.py").write_text("value = 2\n")
    assert deploy.inspect(copied) == {"source": "mismatch", "commit_id": None}
    (copied / deploy.MARKER).unlink()
    assert deploy.inspect(copied) == {"source": "missing", "commit_id": None}
    (root / "control.py").write_text("value = 3\n")
    assert deploy.inspect(root) == {"source": "git_dirty", "commit_id": sha}
    with pytest.raises(ValueError):
        deploy.write_manifest(root)
    (copied / deploy.MARKER).write_text(json.dumps({"schema": 1, "commit_id": sha,
                                                     "files": {"../pc/control.py": ["100644", sha]}}))
    assert deploy.inspect(copied)["source"] == "mismatch"


def test_capture_by_sn_without_changing_result(tmp_path):
    sn = "RP1-TEST"
    cycle = sn + "#1"
    value = {"source": "scp_manifest", "commit_id": "a" * 40}
    with closing(FactoryStore(tmp_path)) as store:
        store.set_model_dof(sn, 24)
        before = store.results(sn)
        revision.record(store, sn, "R1", value, cycle)
        revision.record(store, sn, "R1", value, cycle)
        assert len(ledger.local_events(store, sn)) == 1
        assert revision.current(store, "OTHER") is None and store.results(sn) == before
        assert ("RP1-DEPLOY/1 scp_manifest " + value["commit_id"]).encode() in build_result_csv(store, sn)
        exported = Path(export_result_summary(store, sn, tmp_path / "export"))
        validate_trace(Path(str(exported) + ".trace.json").read_bytes(), exported.read_bytes())
        with pytest.raises(ValueError):
            revision.record(store, sn, "R2", value, cycle)
        with pytest.raises(ValueError):
            revision.record(store, sn, "R1", value, sn + "#2")
    with closing(FactoryStore(tmp_path)) as store:
        assert revision.current(store, sn)["commit_id"] == value["commit_id"]
        revision.record(store, sn, "R1", {"source": "missing", "commit_id": None}, cycle)
        assert revision.current(store, sn)["source"] == "missing"
        assert len(ledger.local_events(store, sn)) == 2


def test_native_button_binds_read_to_selected_sn(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QPushButton

    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    context = {"connected": True, "robot_id": "A", "station_url": "http://127.0.0.1:12345"}
    panel = FactoryPanel(lambda: "", tmp_path, lambda: context)
    panel.sn = "SN-A"
    button = next(b for b in panel.findChildren(QPushButton) if b.text() == "同步部署版本")
    reply = {"commit_id": "b" * 40, "source": "git"}
    monkeypatch.setattr(revision, "request_capture", lambda _, sn: reply)
    pending = []
    monkeypatch.setattr(panel, "_job", lambda fn, done, **kwargs: pending.append((fn(), done)))
    button.click()
    value, done = pending.pop()
    context["robot_id"] = "B"
    with pytest.raises(ValueError):
        done(value)
    assert revision.current(panel.store, panel.sn) is None
    context["robot_id"] = "A"
    button.click()
    value, done = pending.pop()
    done(value)
    assert reply["commit_id"] in panel.deploy_revision_label.text()
    assert revision.current(panel.store, panel.sn)["robot_id"] == "A"
    panel.close()
    app.processEvents()


def test_manifest_includes_initialized_submodule(tmp_path):
    root = tmp_path / "pc"
    child = tmp_path / "motors"
    root.mkdir()
    child.mkdir()
    for repo in (child, root):
        git(repo, "init", "-q")
        (repo / "version.txt").write_text(repo.name)
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
    git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(child), "src/motors")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qam", "add motors")
    commit = deploy.write_manifest(root)
    copied = tmp_path / "robot"
    shutil.copytree(root, copied, ignore=shutil.ignore_patterns(".git"))
    assert deploy.inspect(copied) == {"source": "scp_manifest", "commit_id": commit}
    (copied / "src/motors/version.txt").unlink()
    assert deploy.inspect(copied) == {"source": "mismatch", "commit_id": None}


def test_robot_deploy_history_survives_updates_and_matches_each_read(tmp_path):
    import sqlite3
    from uuid import uuid4

    from rp1_monitor import collector_runtime as runtime

    robot = "R1"
    sn = "RP1-24-01"
    managed = tmp_path / runtime.MANAGED
    rel = "a" * 32
    (managed / "releases" / rel).mkdir(parents=True)
    runtime._write(managed / runtime.MARKER, {"product": runtime.PRODUCT, "schema": 1, "robot_id": robot})
    runtime._write(managed / "installation.json", {"release": rel, "version": "1", "robot_id": robot, "sample_sn": sn})
    src = tmp_path / "roboparty_deploy"
    src.mkdir()
    git(src, "init", "-q")
    def commit(text):
        (src / "control").write_text(text)
        git(src, "add", "control")
        git(src, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", text)
        return git(src, "rev-parse", "HEAD")
    def capture(request_id=None, sample=sn):
        return runtime.main({"action": "capture-deployment", "sn": sample, "robot_id": robot,
                             "capture_id": request_id or str(uuid4())}, _home=tmp_path)
    sha_a = commit("A")
    request_id = str(uuid4())
    first = capture(request_id)
    assert first["saved_on_robot"] and first["commit_id"] == sha_a
    sha_b = commit("B")
    db_path = tmp_path / ".local/share/rp1-factory-results/deploy-versions.sqlite"
    def versions():
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT commit_id,source FROM deploy_versions ORDER BY seq").fetchall()
    assert versions() == [(sha_a, "git")]
    assert capture(request_id) == first
    with pytest.raises(ValueError, match="SN"):
        capture(sample="ANOTHER")
    (src / "control").write_text("uncommitted")
    assert not capture()["saved_on_robot"] and versions() == [(sha_a, "git")]
    git(src, "restore", "control")
    capture()
    deploy.write_manifest(src)
    shutil.rmtree(src / ".git")
    assert capture()["source"] == "scp_manifest"
    (src / "control").write_text("different")
    assert not capture()["saved_on_robot"]
    shutil.rmtree(src)
    assert not capture()["saved_on_robot"]
    assert versions() == [(sha_a, "git"), (sha_b, "git"), (sha_b, "scp_manifest")]
    assert db_path.stat().st_mode & 0o777 == 0o600


def test_transport_contains_standalone_inspector_and_stdin_only(tmp_path):
    from rp1_monitor.collector_manager import _runtime_command
    import os
    import shlex
    from uuid import uuid4

    # Exercise the actual packaged SSH command with a clean HOME and no installed project.
    result = subprocess.run(shlex.split(_runtime_command(deployment=True)), cwd=tmp_path,
                            env={"PATH": os.defpath, "HOME": str(tmp_path)}, capture_output=True, check=True,
                            input=json.dumps({"action": "capture-deployment", "robot_id": "R1", "sn": "S1",
                                              "capture_id": str(uuid4())}).encode())
    answer = json.loads(result.stdout)
    assert answer["ok"] is False and "SN" in answer["error"]


def test_station_capture_returns_only_the_corresponding_robot_receipt(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from rp1_monitor.station import create_station_app
    from rp1_monitor.deploy_policy import station_headers

    directory = tmp_path / "station"
    app = create_station_app(directory)
    api = TestClient(app, base_url="http://127.0.0.1:18980")
    context = {"station_url": "http://127.0.0.1:18980", "robot_id": "R1",
               "station_token_file": directory / "viewer-token.txt", "relay_url": "http://127.0.0.1:9305"}
    value = {"source": "git", "commit_id": "a"*40}
    wrong = False
    def server(query):
        return {**value, "sn": "ANOTHER" if wrong else query.sn, "robot_id": query.robot_id,
                "capture_id": query.capture_id, "saved_on_robot": True}
    monkeypatch.setattr(app.state.station, "deploy_revision", server)
    monkeypatch.setattr(revision.httpx, "Client", lambda **kwargs: api)
    assert revision.request_capture(context, "S1") == value
    wrong = True
    with pytest.raises(ValueError, match="本次登记"):
        revision.request_capture(context, "S1")
    headers = station_headers(context)
    result = api.post("/api/v1/station/deploy-revision/captures",
                      headers={"Authorization": headers["Authorization"]},
                      json={"sn": "S1", "robot_id": "R1", "relay_url": context["relay_url"],
                            "capture_id": "88888888-6666-4444-8888-000000000000"})
    assert result.status_code == 403
