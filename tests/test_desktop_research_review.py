"""Research review is a comparison of the existing records, never a declaration."""

import pytest

pytest.importorskip("PySide6")
from rp1_monitor.desktop_research_review import review_values


def test_review_missing_identity_and_count_never_display_as_matches():
    values = review_values({}, {}, {}, {}, "")
    assert values["记录与导出编号"] == values["工位与执行上下文"] == "待核对"
    assert values["实际对象与计划样品"] == values["原点与导出点数"] == "待核对"
    assert values["序号缺口"] == "—"


def test_review_compares_only_matching_identifiers_and_converts_timezone():
    record = dict(id="record-1", robot_id="A-08", started_at="2026-12-14T06:01:02Z",
                  ended_at="2026-12-14T07:01:02", sample_count=120)
    exported = dict(recording_id="record-1", sample_count=117, sequence_gap_count=0)
    selected = dict(asset_code="16F-025", context=dict(station_id="station-1"))
    values = review_values(record, exported, selected, dict(id="station-5"), "16F-025")
    assert values["记录与导出编号"] == values["实际对象与计划样品"] == "一致"
    assert values["工位与执行上下文"] == values["原点与导出点数"] == "有差异"
    assert values["机器人编号"] == "A-08"
    assert values["序号缺口"] == "0"
    assert values["开始时间"] == "12-14  14:01:02"
    assert values["结束时间"] == "时区未提供"
