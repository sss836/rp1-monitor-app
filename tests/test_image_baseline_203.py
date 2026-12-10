"""A 2.0.3 image can be reassessed without rewriting the board's receipt."""

from copy import deepcopy

import pytest
from PySide6.QtWidgets import QApplication

from rp1_monitor.desktop_board_profile import BoardProfileDialog
from rp1_monitor.factory_board_profile import default_board_profile, factory_board_view
from rp1_monitor.factory_result_summary import _board_rule
from rp1_monitor.factory_store import FactoryStore


def test_old_tui_baseline_failure_is_reassessed_with_complete_203_identity():
    snapshot = {
        "BOARD": "robopi2", "VENDOR": "roboparty-os", "KERNEL_TARGET": "current",
        "VERSION": "26.11.0-trunk-2.0.3", "REVISION": "26.11.0-trunk-2.0.3",
        "IMAGE_UUID": "e8713364-c43f-4b1b-b816-3ebf2939d39c", "BUILD_REPOSITORY_COMMIT": "4b8460569-dirty",
    }
    receipt = {"result": "fail", "details": {"snapshot": snapshot, "mismatches": {
        "VERSION": {"actual": snapshot["VERSION"], "expected": "26.11.0-trunk-2.0.1"},
    }}}
    original = deepcopy(receipt)
    profile = default_board_profile()
    assert factory_board_view("RP002", receipt, profile).label == "通过"
    assert receipt == original
    snapshot["IMAGE_UUID"] = "another-image"
    assert factory_board_view("RP002", receipt, profile).label == "通过"
    del snapshot["IMAGE_UUID"]
    assert factory_board_view("RP002", receipt, profile).label == "通过"
    del snapshot["VERSION"]
    assert factory_board_view("RP002", receipt, profile).label == "未完成"


def test_edit_and_persist_image_versions(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = FactoryStore(tmp_path)
    try:
        dialog = BoardProfileDialog(store.board_profile(), store.save_board_profile)
        assert dialog.image_versions.text() == "2.0.3"
        dialog.image_versions.setText("2.0.3，2.0.4, 2.0.5")
        dialog.save_profile()
        assert dialog.result() == dialog.DialogCode.Accepted
        profile = store.board_profile()
        assert profile["image_versions"] == ["2.0.3", "2.0.4", "2.0.5"]
        for version, label in (("2.0.4", "通过"), ("26.11.0-trunk-2.0.5", "通过"),
                               ("2.0.30", "不通过"), ("2.0.6", "不通过"), ("", "未完成"),
                               ("2.0.3-rc1", "未完成")):
            receipt = {"result": "pass", "details": {"snapshot": {"VERSION": version}}}
            assert factory_board_view("RP002", receipt, profile).label == label
        receipt = {"result": "error", "details": {"snapshot": {"VERSION": "2.0.3"}}}
        assert factory_board_view("RP002", receipt, profile).label != "通过"
        for invalid in ("", "2.0", "2.0.3,2.0.3"):
            dialog.image_versions.setText(invalid)
            with pytest.raises(ValueError):
                dialog.values()
        app.processEvents()
    finally:
        store.close()


def test_report_distinguishes_frozen_version_list_from_old_identity_rule():
    profile = default_board_profile().model_dump()
    for old in (False, True):
        if old:
            del profile["image_versions"]
        row = dict(source_id="RP002", criterion="", criterion_source="")
        _board_rule(row, {}, True, profile)
        assert ("UUID及构建身份" in row["criterion"]) == old
        assert ('"image_versions"' in row["criterion"]) != old
