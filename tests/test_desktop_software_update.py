from dataclasses import asdict

from PySide6.QtWidgets import QApplication
from test_desktop_platform import app, ui  # noqa: F401
from test_software_update import inert_package


def test_update_controls_and_clipboard(ui, tmp_path, monkeypatch):  # noqa: F811
    window, _ = ui
    dialog = window.update_dialog
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr("rp1_monitor.workbench_activity.PROCFS", proc)
    _, data, release = inert_package(tmp_path)
    dialog.checked({"release": asdict(release), "checked_at": "测试时间", "staged": [],
                    "upload_allowed": False, "manifest_digest": "fixture"})
    assert "版本过低" in window.version_button.text()
    root = tmp_path / "cache"
    path = root / "releases" / release.release_id / "package.deb"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    dialog.downloaded({"release": asdict(release), "path": str(path), "cache_root": str(root)})
    assert dialog.progress.value() == 100
    window.factory_panel.busy = True
    assert not dialog.inspect() and "保存" in dialog.status.text()
    window.factory_panel.busy = False
    monkeypatch.setattr("rp1_monitor.update_preflight.pending_desktop_workers", lambda: [])
    dialog.copy_command()
    assert str(path) in QApplication.clipboard().text()
    assert "rp1_monitor.update_commands" in QApplication.clipboard().text()
    assert "自动打开新版" in dialog.status.text()


def test_second_workbench_process_blocks_copy_and_exit_restores_it(ui, tmp_path, monkeypatch):  # noqa: F811
    import os
    import subprocess
    import sys

    window, _ = ui
    dialog = window.update_dialog
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr("rp1_monitor.workbench_activity.PROCFS", proc)
    _, data, release = inert_package(tmp_path)
    root = tmp_path / "cache"
    path = root / "releases" / release.release_id / "package.deb"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    dialog.downloaded({"release": asdict(release), "path": str(path), "cache_root": str(root)})
    monkeypatch.setattr("rp1_monitor.update_preflight.pending_desktop_workers", lambda: [])
    assert dialog.inspect()
    clipboard = QApplication.clipboard()
    clipboard.setText("保持原内容")
    # Use the exact launch argv of the second workbench, with an inert module
    # in a separate process so the test cannot start a station or contact a robot.
    module = tmp_path / "rp1_monitor"
    module.mkdir()
    (module / "__init__.py").touch()
    (module / "pc_cli.py").write_text("import sys\nprint('ready', flush=True)\nsys.stdin.readline()\n")
    with subprocess.Popen([sys.executable, "-m", "rp1_monitor.pc_cli", "desktop"], cwd=tmp_path,
                          env={**os.environ, "PYTHONPATH": str(tmp_path)}, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            (proc / str(child.pid)).symlink_to(f"/proc/{child.pid}", target_is_directory=True)
            dialog.copy_command()
            assert not dialog.copy_button.isEnabled() and "其他工作台" in dialog.status.text()
            assert clipboard.text() == "保持原内容"
            assert child.poll() is None
        finally:
            child.communicate(input="done\n", timeout=5)
    dialog.copy_command()
    assert dialog.copy_button.isEnabled() and str(path) in clipboard.text()
