"""MTBF checkpoint chart for a single segment. Time is measured by the robot."""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

SERIES = (
    (("motor_temperature_max", "电机最高温", "#315ee6"), ("mos_temperature_max", "MOS 最高温", "#079887")),
    (("battery_soc_min", "最低电量", "#079887"),),
    (("missing_ratio", "缺失率", "#bc6807"),),
)


class CheckpointChart(QWidget):
    """Do not guess data between missing checkpoints, or show an unsupported history."""

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(134)
        self.setMinimumWidth(300)
        self.setAccessibleName("运行段累计检查点趋势")
        self.points = ()
        self.mode = 0

    def select(self, index):
        self.mode = max(0, min(index, len(SERIES)-1))
        self.update()

    def reset(self, data):
        self.points = data or ()
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            self._paint(painter)
        finally:
            painter.end()

    def _paint(self, painter):
        signals = SERIES[self.mode]
        face = painter.font()
        face.setPixelSize(12)
        painter.setFont(face)
        rows = []
        for point in self.points:
            values = [point.get(field) for field, _, _ in signals]
            if self.mode == 2 and values[0] is not None:
                values[0] *= 100
            rows.append((point["seconds"], values))
        all_values = [v for _, pair in rows for v in pair if v is not None]
        x = 5
        for _, title, color in signals:
            painter.setPen(QPen(QColor(color), 2.5))
            painter.drawLine(x, 11, x+15, 11)
            painter.setPen(QColor("#475e7d"))
            painter.drawText(x+22, 15, title)
            x += 110
        if not all_values:
            painter.setPen(QColor("#697d96"))
            painter.drawText(self.rect(), Qt.AlignCenter, "暂无检查点数据" if rows else "同步后查看运行段检查点")
            return
        start, end = rows[0][0], rows[-1][0]
        low, high = min(all_values), max(all_values)
        step = max(0.25 if self.mode else 1.0, (high-low)/3)
        bottom = max(0.0, low-step/2) if self.mode else low-step/2
        top = bottom + step*4
        width, height = self.width()-72, self.height()-55
        for i in range(5):
            y = 31+height*i/4
            painter.setPen(QPen(QColor("#e0e7ef"), 1, Qt.DashLine))
            painter.drawLine(QPointF(53, y), QPointF(53+width, y))
            painter.setPen(QColor("#5c7089"))
            painter.drawText(QRectF(0, y-9, 47, 18), Qt.AlignRight | Qt.AlignVCenter,
                             f"{top-step*i:.1f}" + ("%" if self.mode else "°"))
        scale = max(end-start, 1)
        coords = [start] if start == end else [start+(end-start)*i/4 for i in range(5)]
        for t in coords:
            x = 53+width*(t-start)/scale
            minutes = int(t // 60)
            painter.drawText(QRectF(x-28, self.height()-20, 52, 18), Qt.AlignCenter,
                             f"{minutes//60:02}:{minutes%60:02}")
        for index, (_, _, color) in enumerate(signals):
            painter.setPen(QPen(QColor(color), 2))
            previous = None
            for elapsed, values in rows:
                value = values[index]
                if value is None:
                    previous = None
                    continue
                pos = QPointF(53+width*(elapsed-start)/scale, 31+height*(top-value)/(top-bottom))
                if previous and 0 < elapsed-previous[0] < 450:
                    painter.drawLine(previous[1], pos)
                if len(rows) < 48 or not previous or elapsed == end:
                    painter.setBrush(QColor("white"))
                    painter.drawEllipse(pos, 2.7, 2.7)
                previous = elapsed, pos
