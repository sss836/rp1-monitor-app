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
    monkeypatch.setattr(revision, "request_read", lambda _: reply)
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
