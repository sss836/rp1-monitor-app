import json
import zipfile

from PySide6.QtWidgets import QApplication

from rp1_monitor.desktop_logs import DesktopLogs, LogModel, export_bundle
from rp1_monitor.logging_setup import registry


def test_model_detail_filters_and_export(tmp_path):
    app = QApplication.instance() or QApplication([])
    model = LogModel(capacity=2)
    rows = [dict(ts=str(n), level="ERROR" if n==2 else "INFO", event=f"event.{n}",
                 role="desktop", message="测试", incident="demo") for n in range(3)]
    model.append(rows)
    assert model.rowCount() == 2
    model.filter({"level":"ERROR", "q":"测试"})
    assert model.rowCount() == 1
    page = DesktopLogs(None)
    page.model.append(rows)
    page.inspect(page.model.index(2, 0))
    assert "event.2" in page.detail.toPlainText()
    registry.add("unit-test-fixture-secret")
    (tmp_path / "desktop.jsonl").write_text(json.dumps({"message":"unit-test-fixture-secret"}))
    dest = tmp_path / "diag.zip"
    export_bundle(dest, [tmp_path], {"text":"postgresql://x:ppp@host/db"})
    with zipfile.ZipFile(dest) as data:
        content = b"".join(data.read(name) for name in data.namelist())
        assert b"unit-test-fixture-secret" not in content and b"postgresql://" not in content
    page.close()
    app.processEvents()
