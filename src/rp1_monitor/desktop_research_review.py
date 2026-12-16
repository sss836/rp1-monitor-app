"""Read-only reference panel for the existing research wizard.

The original recording is not a declaration of duration, station, SN, or test
outcome. Compare only fields for which the two sources use the same identifier.
"""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


def _stamp(value):
    if not value:
        return "—"
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return "时区未提供"
        return stamp.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d  %H:%M:%S")
    except (OverflowError, ValueError):
        return "时间待核对"


def _comparison(a, b):
    if a in (None, "") or b in (None, ""):
        return "待核对"
    return "一致" if str(a) == str(b) else "有差异"


def review_values(record, exported, selected, station, actual):
    """Return traceable fields only, and flag source/manifest differences explicitly."""
    raw = exported.get("recording") or record
    context = selected.get("context") or {}
    origin = record.get("recording_id") or record.get("id")
    values = {
        "记录编号": raw.get("run_number") or raw.get("recording_id") or raw.get("id"),
        "数据来源": raw.get("source_kind"),
        "机器人编号": raw.get("robot_id"),
        "开始时间": _stamp(raw.get("started_at")),
        "结束时间": _stamp(raw.get("ended_at")),
        "已导出原始点": exported.get("sample_count"),
        "序号缺口": exported.get("sequence_gap_count"),
        "记录与导出编号": _comparison(origin, exported.get("recording_id")),
        "原点与导出点数": _comparison(record.get("sample_count"), exported.get("sample_count")),
        "实际对象与计划样品": _comparison(actual.strip(), selected.get("asset_code")),
        "工位与执行上下文": _comparison(station.get("id"), context.get("station_id")),
    }
    return {k: str(v) if v not in (None, "") else "—" for k, v in values.items()}


class ResearchReview(QFrame):
    """Refresh on visibility and selections. Do not preserve a second private copy."""

    def __init__(self, host):
        super().__init__()
        self.host = host
        self.setObjectName("rdReview")
        self.setStyleSheet("""
        QFrame#rdReview { background:white;border:1px solid #dde4ef;border-radius:11px; }
        QFrame#rdReview QLabel { background:transparent;border:0;color:#596e87;font-size:14px;padding:2px; }
        QFrame#rdReview QLabel[heading="true"] { color:#152740;font-size:17px;font-weight:700; }
        QFrame#rdReview QLabel[field="true"] { color:#243957;font-weight:600; }
        QFrame#rdReview QLabel[result="一致"] { color:#04795d; }
        QFrame#rdReview QLabel[result="有差异"] { color:#a83d27; }
        QFrame#rdReview QLabel[result="待核对"] { color:#915804; }
        QFrame#rdReview QLabel[caption="true"] { background:#f1f5fd;padding:9px;border-radius:6px;font-size:13px; }
        """)
        body = QVBoxLayout(self)
        body.setContentsMargins(18, 14, 18, 14)
        body.setSpacing(8)
        self.fields = {}
        names = list(review_values({}, {}, {}, {}, ""))
        for title, section in (("已选原始记录  ·  北京时间", names[:7]), ("关联核对", names[7:])):
            heading = QLabel(title)
            heading.setProperty("heading", True)
            body.addWidget(heading)
            grid = QGridLayout()
            grid.setVerticalSpacing(5)
            grid.setHorizontalSpacing(12)
            grid.setColumnStretch(1, 1)
            for i, name in enumerate(section):
                value = QLabel("—")
                value.setAccessibleName("关联核对 " + name)
                value.setTextFormat(Qt.TextFormat.PlainText)
                value.setProperty("field", True)
                value.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
                value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                self.fields[name] = value
                grid.addWidget(QLabel(name), i, 0)
                grid.addWidget(value, i, 1)
            body.addLayout(grid)
            body.addSpacing(4)
        caption = QLabel("仅比对已提供的字段。请核实机器人与样品的对应关系，原监控时间不代填测试时长。")
        caption.setWordWrap(True)
        caption.setProperty("caption", True)
        body.addWidget(caption)
        body.addStretch()
        for selector in (host.research_record, host.research_station, host.research_context,
                         host.research_catalog, host.research_campaign):
            selector.currentIndexChanged.connect(self.refresh)
        host.research_object.textChanged.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event):
        for label in self.fields.values():
            label.setText("—")
            label.setToolTip("")
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.refresh()

    def refresh(self, *_args):
        if not self.isVisible():
            return
        host = self.host
        values = review_values(host.research_record.currentData() or {}, host._exports or {},
                               host.research_context.currentData() or {},
                               host.research_station.currentData() or {}, host.research_object.text())
        for key, value in values.items():
            label = self.fields[key]
            label.setToolTip("<qt>" + escape(value) + "</qt>")
            label.setText(label.fontMetrics().elidedText(value, Qt.ElideRight, max(label.width()-5, 64)))
            result = value if value in {"一致", "有差异", "待核对"} else ""
            if result != label.property("result"):
                label.setProperty("result", result)
                label.style().unpolish(label)
                label.style().polish(label)


def research_step(host, form):
    wrapper = QWidget()
    split = QHBoxLayout(wrapper)
    split.setContentsMargins(0, 0, 0, 0)
    split.setSpacing(14)
    split.addWidget(form, 7)
    host.research_review = ResearchReview(host)
    split.addWidget(host.research_review, 5)
    return wrapper
