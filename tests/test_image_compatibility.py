"""Synthetic cross-version fixtures. No SSH, real hardware, or stored customer results."""
from contextlib import closing
import io
import json
import zipfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtWidgets import QApplication

from rp1_monitor import image_environment as probe
from rp1_monitor.desktop_board_profile import BoardProfileDialog
from rp1_monitor.factory_board_profile import (
    BoardTestProfile,
    default_board_profile,
    detected_image,
    factory_board_view,
)
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.image_compatibility import case_guidance, deploy_summary
from rp1_monitor.postzero_reader import HIP_INTERFACE, HIP_ROBOT, HIP_ZERO
from rp1_monitor.robopi_tui import TuiRunner, check_metadata


def observation(image, key, version, details=None, status="pass"):
    release = dict(VERSION="27.02.0-trunk-" + image, REVISION="27.02.0-trunk-" + image,
                   BOARD="robopi2", VENDOR="roboparty-os")
    if key == "RP002":
        details = dict(snapshot=release, mismatches={})
        if version != "1.0":
            details.update(mode="consistency", board="robopi2", checks=[dict(check="BOARD", ok=True)])
    return dict(id=key, source_kind="simulated", robot_id="SIM-01", tui_version="fixture",
                report_id=str(uuid4()), created_at=datetime.now(timezone.utc).isoformat(),
                result=status, message="simulated", details=details,
                factory_observations=dict(environment=dict(image=deepcopy(release), runtime=deepcopy(release)),
                                          plugin_versions={key: version}))


@pytest.mark.parametrize("image,identity,network,hub", [
    ("2.0.3", "1.0", "1.0", "1.0"), ("2.0.4", "1.1", "1.0", "1.0"),
    ("2.0.5", "1.2", "1.1", "1.1"), ("2.0.4", "1.2", "1.1", "1.0"),
    ("2.0.5", "1.1", "1.0", "1.1")])
def test_installed_versions_dispatch_independently(image, identity, network, hub):
    standard = default_board_profile()
    standard.image_versions = [image]
    nic = dict(name=standard.ethernet_interfaces[0], operstate="up", carrier="1")
    if network == "1.1":
        nic.update(driver="test-net", speed="1000Mb/s", ipv4="")
    heads = {"RP002": observation(image, "RP002", identity),
             "RP003": observation(image, "RP003", network, {"interfaces": [nic]}, "needs_review"),
             "RP012": observation(image, "RP012", hub, {"hubs": [dict(device="4-1.2", speed_mbps="5000")]})}
    original = deepcopy(heads)
    for key, head in heads.items():
        view = factory_board_view(key, head, standard, heads)
        assert view.label == "通过", view
        assert f"镜像 {image} · {key} 插件" in view.readings[0]
        if key == "RP003":
            assert ("test-net" in view.text()) == (network == "1.1")
            nic["carrier"] = "0"
            assert factory_board_view(key, head, standard, heads).label == "不通过"
            nic["carrier"] = "1"
    assert heads == original


def test_mixed_identity_and_vendor_cannot_be_overridden():
    row = observation("2.0.5", "RP002", "1.2", status="fail")
    profile = default_board_profile()
    profile.image_versions = ["2.0.5"]
    row["details"]["mismatches"] = {"VENDOR": {"actual": "robo-os", "expected": "roboparty-os"}}
    for item in [row["details"]["snapshot"], *row["factory_observations"]["environment"].values()]:
        item["VENDOR"] = "robo-os"
    assert detected_image(row) == "2.0.5"
    assert factory_board_view("RP002", row, profile).label == "不通过"
    net = observation("2.0.4", "RP003", "1.1", {"interfaces": []})
    assert "不一致" in factory_board_view("RP003", net, profile, {"RP002": row}).summary
    row["factory_observations"]["environment"]["runtime"]["VERSION"] = "2.0.3"
    assert detected_image(row) is None
    assert factory_board_view("RP002", row, profile).label != "通过"


@pytest.mark.parametrize("hubs", [[], [{"device": "usb6", "speed_mbps": 5000}],
                                  [{"device": "6-1", "speed_mbps": 480}], [{"device": "6-2"}]])
def test_superspeed_peripheral_is_not_a_hub(hubs):
    details = {"hubs": hubs, "superspeed_devices": [{"device": "4-1", "speed_mbps": "10000"}]}
    row = observation("2.0.5", "RP012", "1.1", details)
    assert factory_board_view("RP012", row, default_board_profile()).label == "未完成"


def test_profile_editor_selection_freeze_and_restore(tmp_path):
    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path)) as store:
        profile = store.board_profile()
        profile["image_versions"] = ["2.0.3", "2.0.5"]
        dialog = BoardProfileDialog(profile, store.save_board_profile, image="2.0.5")
        dialog.ethernet.setText("eth_test")
        dialog.motor_versions.setText("F205")
        dialog.save_profile()
        standard = BoardTestProfile.model_validate(store.board_profile())
        assert standard.effective("2.0.3").ethernet_interfaces == profile["ethernet_interfaces"]
        assert standard.effective("2.0.5").motor_firmware_versions == ["F205"]
        heads = {"RP002": observation("2.0.5", "RP002", "1.2"),
                 "RP003": observation("2.0.5", "RP003", "1.1",
                                      {"interfaces": [dict(name="eth_test", operstate="up", carrier=1)]})}
        board = store.save_board_snapshot("TEST205", "SIM-01", "simulated", heads)
        frozen = board["assessment"]
        assert frozen["profile_source"] == "image" and frozen["image_version"] == "2.0.5"
        assert frozen["checks"]["RP003"]["label"] == "通过"
        dialog = BoardProfileDialog(standard, store.save_board_profile, image="2.0.5")
        dialog.follow_common.setChecked(True)
        dialog.save_profile()
        assert store.board_profile()["image_profiles"] == {}
        assert store.board_snapshot("TEST205")["assessment"] == frozen
    app.processEvents()


def test_probe_duplicate_fields_and_deploy_separation(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    f = etc / "armbian-image-release"
    f.write_text('BOARD=robopi2\nVERSION="2.0.5"\nIMAGE_UUID=a\nIMAGE_UUID=b\nSECRET=hidden\n')
    root = tmp_path / "roboparty_deploy/install"
    (root / "roboparty_inference").mkdir(parents=True)
    env = probe.observe(tmp_path, tmp_path)
    assert env["layout"] == "isolated" and env["image"]["duplicate"] == ["IMAGE_UUID"]
    assert "hidden" not in json.dumps(env)
    (root / "share/roboparty_inference").mkdir(parents=True)
    assert probe.observe(tmp_path, tmp_path)["layout"] == "conflict"


@pytest.mark.parametrize("dof", [24, 28])
def test_case_inventory_cannot_infer_model_or_trigger_actions(dof):
    row = observation("2.0.5", "RP002", "1.2")
    env = row["factory_observations"]["environment"]
    env.update(layout="isolated", can=["can0", "can1", "can2", "can3", "can_hipnuc"],
               tools=["light", "ros", "inference", "setup"], interface=HIP_INTERFACE,
               models={str(n): dict(robot=HIP_ROBOT[n], installed=HIP_ROBOT[n],
                                    zero=HIP_ZERO[n], opt="0"*64) for n in (24, 28)})
    notes = case_guidance(row, dof)
    assert len(notes) == 13 and "3199d57" in notes["SYS-005"] and "/opt" in notes["SYS-006"]
    assert ("不适用" in notes["SYS-011"]) == (dof == 28)
    assert ("不适用" in notes["SYS-013"]) == (dof == 24)
    env["models"][str(dof)]["installed"] = "x"
    assert "不一致" in deploy_summary(env, dof)


def test_catalog_version_change_rejected_and_bundle_matches(monkeypatch):
    runner = TuiRunner(Path("/synthetic"))
    plugin = dict(id="RP003", version="1.1", clients=["csharp"], safety="passive", lifecycle="official")
    with pytest.raises(ValueError, match="RP003"):
        check_metadata({**plugin, "version": "9.0"})
    catalog = dict(schema_version=3, tests=[plugin])
    receipt = {"results": [{"id": "RP003", "plugin": {**plugin, "version": "1.0"}}], "selected": "RP003"}
    monkeypatch.setattr(runner, "invoke", lambda args: catalog if args == ["--list"] else receipt)
    monkeypatch.setattr("rp1_monitor.robopi_tui.validate_native_report", lambda raw: raw)
    with pytest.raises(ValueError, match="执行期间"):
        runner.run("RP003")
    root = Path(probe.__file__).parent
    with zipfile.ZipFile(root / "data/collector-bundle.zip") as bundle:
        name, = [x for x in bundle.namelist() if "rp1_monitor_robot-" in x]
        with zipfile.ZipFile(io.BytesIO(bundle.read(name))) as wheel:
            for file in ("board_diagnostics.py", "robopi_tui.py", "image_environment.py"):
                assert wheel.read("rp1_robot/" + file) == (root / file).read_bytes()


def test_single_network_check_auto_matches_without_manual_image_selection():
    profile = default_board_profile().model_dump()
    profile["image_profiles"] = {"2.0.5": {**{key: value for key, value in profile.items()
        if key not in ("image_identity", "image_versions", "image_profiles")}, "ethernet_interfaces": ["wired1"]}}
    row = observation("2.0.5", "RP003", "1.1", {"interfaces": [
        dict(name="wired1", operstate="up", carrier="1", driver="test")]}, "needs_review")
    assert factory_board_view("RP003", row, profile).label == "通过"
    row["factory_observations"]["environment"]["runtime"]["REVISION"] = "2.0.3"
    assert factory_board_view("RP003", row, profile).label == "未完成"


def test_display_uses_actual_measurement_and_invalidates_on_machine_change():
    from rp1_monitor.desktop_operations import BoardDiagnosticsPanel

    app = QApplication.instance() or QApplication([])
    panel = BoardDiagnosticsPanel(lambda: "")
    panel.set_robot("SIM-01", source_kind="simulated", connected=True)
    row = observation("2.0.5", "RP002", "1.2")
    panel.reports["RP002"] = row
    panel._render_table()
    assert "2.0.5" in panel.image_button.text() and panel.image_button.isEnabled()
    panel.image_button.click()
    assert panel.profile_dialog.image == "2.0.5"
    panel.profile_dialog.reject()
    panel.set_robot("SIM-02", source_kind="simulated", connected=True)
    assert not panel.image_button.isEnabled() and "2.0.5" not in panel.profile_note.text()
    panel.close()
    app.processEvents()
