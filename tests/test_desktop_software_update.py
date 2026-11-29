from dataclasses import asdict

from PySide6.QtWidgets import QApplication
from test_desktop_platform import app, ui  # noqa: F401
from test_software_update import inert_package


def test_update_controls_and_clipboard(ui, tmp_path, monkeypatch):  # noqa: F811
    window, _ = ui
    dialog = window.update_dialog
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
