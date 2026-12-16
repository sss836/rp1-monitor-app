"""Server-managed plans on an isolated desktop and mock robot, no hardware or network."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from test_desktop_platform import app  # noqa: F401
from test_mtbf_auto import AUTO, SN, START, Research, desktop, device  # noqa: F401
from test_mtbf_auto_panel import ui  # noqa: F401
from test_mtbf_sync import PLAN, identity, key

from rp1_monitor import mtbf_auto, mtbf_events, mtbf_sync

BASE = datetime(2025, 4, 15, 8, tzinfo=timezone.utc)
SAMPLE = "RD-SYS-NEW-09"


def hour(number):
    return (BASE + timedelta(hours=number)).isoformat() if number is not None else None


def period(left, right):
    return {"start": hour(left), "end": hour(right)}


def targets(**changes):
    return {"code": "MTBF-XYZ", "name": "大步快走", "version": 2,
            "hours": 2.75, "task_hours": {"WALK_UNLOADED": 2.5, "DANCE": 0, "DYNAMIC_FAST": 0.25},
            "windows": [period(None, None)], **changes}


class Managed(Research):
    def __init__(self, sample=SAMPLE):
        super().__init__()
        self.plans[0].update(plan_code=sample, test_plan=targets())

    def call(self, method, path, payload=None, key=None):
        result = super().call(method, path, payload=payload, key=key)
        return {**result, "managed_plans": True} if path.endswith("/plans") else result


def run(start, *, code=SAMPLE, action="WALK_UNLOADED", sn=SN):
    fields = identity(str(uuid4()), sn=sn, plan_code=code, action=action)
    return [
        mtbf_events.make_event(**fields, at=hour(start), elapsed_seconds=0, kind="started", sequence=0, data={}),
        mtbf_events.make_event(**fields, at=hour(start + 1), elapsed_seconds=3600, kind="ended", sequence=1,
                               data={"reason": "normal", "fault": "", "key": key(3600), "raw": None}),
    ]


def test_sn_takes_current_plan_and_preserves_history_on_membership_changes(tmp_path, device):  # noqa: F811
    server = Managed()
    # Starts exactly at inclusion, overlaps removal, exactly at exclusion, and after rejoining.
    events = run(0) + run(1, action="DANCE") + run(1.5, action="DYNAMIC_FAST") + run(3, code=mtbf_auto.sn_code(SN))
    device.robot.observe(*events, *run(5, sn="OTHER"))
    server.plans[0]["test_plan"] = targets(windows=[period(3, None), period(0, 1.5)])
    with closing(desktop(tmp_path, server)) as service:
        view = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert view["identity"]["matched_code"] == SAMPLE
        assert view["test_plan"]["name"] == "大步快走" and view["test_plan"]["version"] == 2
        assert view["plan_segment_count"] == 3 and view["total"] == 4
        assert view["progress"]["hours_total"] == 3
        assert view["progress"]["plan_hours"] == 2.75 and view["progress"]["completion"] > 1
        walk, fast, _, dance, _ = view["progress"]["actions"]
        assert walk["hours"] == 2 and walk["completion"] == pytest.approx(0.8)
        assert fast["hours"] == 0 and fast["plan_hours"] == .25
        assert dance["hours"] == 1 and dance["plan_hours"] is None and dance["completion"] is None
        old = [s for s in view["segments"] if not s["in_test_plan"]]
        assert len(old) == 1 and old[0]["started_at"] == hour(1.5)
        details = service.operation("mtbf_details", {**AUTO, "plan_code": SAMPLE, "segment_id": old[0]["segment_id"]})
        assert details["details"]["segment"]["action"] == "DYNAMIC_FAST"
        # Editing the goal reuses the same observations; changing membership does not.
        server.plans[0]["test_plan"].update(name="新目标", hours=6, task_hours={"WALK_UNLOADED": 6}, version=3)
        edited = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert edited["progress"]["completion"] == 0.5 and edited["test_plan"]["name"] == "新目标"
        server.plans[0]["test_plan"] = targets(code="MTBF-2", name="二期", windows=[period(1.5, 3)])
        other = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert other["plan_segment_count"] == 1 and other["total"] == 4
        # First 30 minutes overlap the previous plan’s earlier dance.
        assert other["progress"]["hours_total"] == 0.5
        assert other["progress"]["overlap_hours"] == 0.5
        assert other["progress"]["actions"][1]["completion"] == 2
        server.plans[0]["test_plan"] = None
        disabled = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert disabled["test_plan"] is None and disabled["plan_segment_count"] is None
        assert disabled["progress"]["plan_hours"] is None and disabled["total"] == 4
        assert all(a["plan_hours"] is None for a in disabled["progress"]["actions"])
        assert "无生效计划" in disabled["identity"]["plan_label"]
        assert device.robot.lines()[:len(events)] == events


def test_change_of_plan_does_not_interrupt_run_or_reassign_its_start(tmp_path, device):  # noqa: F811
    server = Managed(PLAN)
    with closing(desktop(tmp_path, server)) as service:
        service.operation("mtbf_sync", AUTO)
        live = service.operation("mtbf_start", {**START, "action": "DANCE"})["mtbf"]
        run_id = live["current"]["segment_id"]
        assert live["plan_segment_count"] == 1
        after_start = (mtbf_events.parse_at(live["current"]["started_at"]) + timedelta(seconds=1)).isoformat()
        server.plans[0]["test_plan"] = targets(code="MTBF-NEXT", windows=[{"start": after_start, "end": None}])
        device.checkpoint(300)
        live = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert live["current"]["segment_id"] == run_id
        assert any("当前段" in notice for notice in live["warnings"])
        ended = service.operation("mtbf_end", {**AUTO, "segment_id": run_id, "plan_code": PLAN})["mtbf"]
        assert not ended["current"] and ended["total"] == 1 and ended["plan_segment_count"] == 0
        assert ended["progress"]["hours_total"] == 0
        assert [e for _, e in server.rows] == device.robot.lines()


def test_offline_auto_never_assigns_the_reference_or_another_samples_target(tmp_path, device):  # noqa: F811
    with closing(desktop(tmp_path)) as service:
        view = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert view["progress"]["plan_hours"] is None and not view["test_plan"]["code"]
    server = Managed()
    with closing(desktop(tmp_path, server)) as service:
        service.operation("mtbf_sync", AUTO)
        server.offline = True
        old = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert old["test_plan"]["cached"] is True
        server.offline = False
        server.plans[0]["serial_number"] = "OTHER"
        different = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert not different["identity"]["matched_code"] and different["progress"]["plan_hours"] is None


@pytest.mark.parametrize("change", [
    {"windows": []}, {"windows": [period(0, 0)]}, {"windows": [period(None, None), period(0, 1)]},
    {"windows": [{"start": "2026-01-01", "end": None}]}, {"version": True}, {"task_hours": {"DANCE": -1}},
    {"hours": 999}, {"task_hours": {"DANCE": float("nan")}}, {"task_hours": {"EPIC": 2.75}},
])
def test_malformed_plan_never_imports_all_periods(change):
    server = Managed()
    row = deepcopy(server.plans[0])
    row["test_plan"].update(change)
    with pytest.raises(mtbf_sync.MtbfSyncError, match="计划"):
        mtbf_auto.plan_items({"managed_plans": True, "items": [row]})


def test_qt_autorefresh_shows_custom_targets_and_non_plan_history(ui, device, tmp_path):  # noqa: F811
    panel = ui.panel
    server = Managed()
    server.plans[0]["test_plan"]["windows"] = [period(2, None)]
    device.robot.observe(*run(0), *run(2))
    with closing(desktop(tmp_path, server)) as service:
        ui.calls[-1][2](service.operation("mtbf_sync", AUTO))
        assert "大步快走" in panel.progress_heading.text() and "2.75 h" in panel.progress_heading.text()
        assert "第 2 版" in panel.progress_heading.toolTip()
        assert "本期 1" in panel.segment_heading.text() and "历史" in panel.segments.item(1, 0).text()
        assert panel.progress.item(0, 2).text() == "2.5" and panel.progress.item(3, 2).text() == "—"
        panel.action.setCurrentIndex(panel.action.findData("DANCE"))
        assert panel.start_button.isEnabled()
        server.plans[0]["test_plan"] = None
        panel._next_sync = 0
        panel.tick()
        ui.calls[-1][2](service.operation("mtbf_sync", AUTO))
        assert "无生效计划" in panel.connection.text()
        assert "大步快走" not in panel.progress_heading.text() and not panel.action_progress.isVisible()
        assert panel.progress.item(5, 2).text() == "—"


def test_new_plan_does_not_recount_time_covered_by_prior_plan(tmp_path, device):  # noqa: F811
    server = Managed()
    server.plans[0]["test_plan"] = targets(windows=[period(0.5, None)])
    device.robot.observe(*run(0), *run(0.5, action="DANCE", code=mtbf_auto.sn_code(SN)))
    with closing(desktop(tmp_path, server)) as service:
        view = service.operation("mtbf_sync", AUTO)["mtbf"]
        assert view["plan_segment_count"] == 1 and view["total"] == 2
        assert view["progress"]["hours_total"] == .5
        assert view["progress"]["overlap_hours"] == .5
        assert all(row["duration_seconds"] == 3600 for row in view["segments"])
