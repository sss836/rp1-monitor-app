"""Edit local motor targets without establishing a robot connection."""
import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from . import motor_profile_store
from .logging_setup import new_incident
from .motor_parameters_remote import MODEL_NAMES, make_profile


def profile_error(parent, error):
    incident = new_incident()
    logging.getLogger(__name__).exception("motor.profile_error", extra={"incident": incident})
    QMessageBox.warning(parent, "工位参数", f"{error}\n诊断编号 {incident}")


class MotorProfileDialog(QDialog):
    def __init__(self, profile, parent=None):
        super().__init__(parent)
        self.setWindowTitle("SYS-004 · 分型号目标参数")
        self.resize(540, 630)
        self.profile = profile
        self.drafts = {key: {field: str(value) for field, value in row.items()}
                       for key, row in profile["models"].items()}
        self.current_model = None
        layout = QVBoxLayout(self)
        self.models = QComboBox()
        self.models.addItems(MODEL_NAMES)
        layout.addWidget(self.models)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["参数（Pn 为原始整数）", "目标值"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        self.status = QLabel(f"工位配置 {profile['version'][:12]}\n{motor_profile_store.PROFILE_PATH}")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        save = QPushButton("保存到上位机")
        layout.addWidget(save)
        save.clicked.connect(self.save)
        self.models.currentIndexChanged.connect(self.show_model)
        self.show_model(0)

    def capture(self):
        if self.current_model is not None:
            for i, field in enumerate(self.drafts[self.current_model]):
                self.drafts[self.current_model][field] = self.table.item(i, 1).text().strip()

    def show_model(self, index):
        self.capture()
        self.current_model = str(index)
        row = self.drafts[self.current_model]
        self.table.setRowCount(len(row))
        labels = {"POS": "POS 上限 (rad)", "SPD": "SPD 上限 (rad/s)", "TOR": "TOR 上限 (N·m)",
                  "CUR": "CUR 上限 (A)", "CAN_TIMEOUT": "CAN_TIMEOUT (ms，0 关闭保护)",
                  "PnE71": "PnE71 过压阈值 (V)"}
        for i, (key, value) in enumerate(row.items()):
            label = QTableWidgetItem(labels.get(key, key))
            label.setFlags(label.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(i, 0, label)
            self.table.setItem(i, 1, QTableWidgetItem(value))

    def save(self):
        self.capture()
        try:
            models = {}
            for model, row in self.drafts.items():
                values = models[model] = {}
                for key, value in row.items():
                    try:
                        values[key] = float(value)
                    except ValueError:
                        raise ValueError(f"{MODEL_NAMES[int(model)]} {key} 需要数值") from None
            self.profile = motor_profile_store.save_profile(make_profile(models), self.profile["version"])
        except (OSError, ValueError) as error:
            profile_error(self, error)
            return
        self.accept()


def edit_motor_profile(parent):
    try:
        profile = motor_profile_store.load_profile()
    except (ValueError, OSError) as error:
        profile_error(parent, error)
        return False
    return MotorProfileDialog(profile, parent).exec() == QDialog.DialogCode.Accepted
