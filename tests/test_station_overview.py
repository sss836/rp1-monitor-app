"""Offline workstation overview and cross-page navigation, without a real gateway."""

from datetime import datetime, timezone

import pytest
from test_desktop_platform import app, sign_in, ui  # noqa: F401


def simulated_frame(count):
    values = {
        f"joint.{index}.{signal}": value
        for index in range(count)
        for signal, value in (
            ("motor_temperature", 43.0),
            ("mos_temperature", 38.0),
            ("position", index * 0.001),
            ("velocity", 0.0),
            ("torque", 1.6),
            ("policy_target", 0.01),
            ("fault_code", 32 if index == 7 else 0),
        )
    }
    return dict(
        sampled_at=datetime.now(timezone.utc).isoformat(), stream_id="mock",
        source_kind="simulated", robot_id="SIM-TEST",
        joint_names=[f"J{index:02}" for index in range(count)],
        values=values, ages_ms={key: 20 for key in values},
    )


@pytest.mark.parametrize("count", [24, 28])
def test_overview_preserves_joint_identity_and_clears_stale_data(ui, count):  # noqa: F811
    window, _ = ui
    frame = simulated_frame(count)
    frame["ages_ms"]["joint.7.velocity"] = 1001
    frame["ages_ms"]["joint.7.position"] = 1000
    window.render_health(frame)
    grid = window.overview_tiles
    assert set(grid.tiles) == set(range(count))
    assert window.fail_count.text() == "1"
    assert grid.tiles[7].property("state") == "fault"
    picked = []
    grid.clicked_joint.connect(picked.append)
    grid.tiles[count - 1].click()
    assert picked == [count - 1]
    panel = window.feedback
    assert panel.table.rowCount() == count
    panel.only.click()
    assert panel.table.rowCount() == 1
    assert panel.table.item(0, 0).text() == "J07"
    assert panel.table.item(0, 6).text() == "0.007"
    assert panel.table.item(0, 7).text() == "—"
    panel.clicked_joint.connect(picked.append)
    panel.table.cellActivated.emit(0, 0)
    assert picked[-1] == 7
    window.render_health(frame, stale=True)
    assert not grid.tiles and not grid.empty.isHidden()
    assert panel.table.rowCount() == 0
    assert window.fail_count.text() == "—"


def test_local_rail_from_platform_has_one_active_page_and_preserves_session(app, ui):  # noqa: F811
    window, service = ui
    sign_in(app, window, service)
    window.select_domain("RESEARCH")
    assert window.nav.checkedId() == -1
    window.nav.button(9).click()
    assert window.platform_stack.currentWidget() is window.local_workbench
    assert window.nav.checkedId() == window.pages.currentIndex() == 9
    assert window.local_nav.isChecked() and not window.research_nav.isChecked()
    assert window._valid_session()
