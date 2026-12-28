"""两页共用的常驻提示和按位置重拍对话框。"""
from ..repetitions import add_positions
from core.custom_material import CustomMaterial

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QVBoxLayout,
)

COLORS = {
    "waiting": ("#2c333b", "#d4dbe4"),
    "reading": ("#433412", "#ffcf64"),
    "ready": ("#123e32", "#80efbc"),
    "locked": ("#153854", "#90ceff"),
    "complete": ("#12402d", "#90f5ac"),
    "error": ("#551f27", "#ffb4b5"),
}


def position(step):
    return f"Rep{step.rep}" + {"front": " 正面", "side": " 侧面", "": ""}[step.side]


def identity(info):
    if isinstance(info, CustomMaterial):
        return f"{info.accession_no} · 群体 {info.population_name} · 仅本机"
    return f"{info.accession_no} · 第 {info.row_no} 行 · {info.code}"


def plain_label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


class CaptureStatus(QFrame):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("captureStatus")
        self.kind = ""
        self._last = None
        self.title = plain_label()
        self.detail = plain_label()
        self.action, self.cancel = QPushButton(), QPushButton()
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(self.title)
        text.addWidget(self.detail)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(15, 8, 14, 8)
        layout.setSpacing(10)
        layout.addLayout(text, 1)
        for button in (self.cancel, self.action):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setMinimumHeight(36)
            layout.addWidget(button)
        self.hide()

    def present(self, kind, title, detail, action="", cancel=""):
        data = kind, title, detail, action, cancel
        if data == self._last and not self.isHidden():
            return
        self._last = data
        bg, fg = COLORS[kind]
        if self.kind != kind:
            self.kind = kind
            self.setStyleSheet(f"QFrame#captureStatus {{background:{bg};border-left:5px solid {fg};}}")
            self.title.setStyleSheet(f"background:transparent;color:{fg};font-size:20px;font-weight:700;")
            self.detail.setStyleSheet("background:transparent;color:#f3f5fa;font-size:14px;")
            self.action.setStyleSheet(
                f"QPushButton {{background:{fg};color:#14212a;padding:6px 14px;"
                "border:1px solid transparent;border-radius:5px;font-size:14px;font-weight:700;}"
                "QPushButton:hover {border:1px solid white;}"
                "QPushButton:pressed {background:#ffffff;}")
        self.title.setText(title)
        self.detail.setText(detail)
        for button, value in ((self.action, action), (self.cancel, cancel)):
            button.setText(value)
            button.setVisible(bool(value))
        self.show()


class RetakeDialog(QDialog):
    def __init__(self, parent, info, steps):
        super().__init__(parent)
        self.setWindowTitle("确认覆盖重拍")
        self.setMinimumWidth(455)
        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        title = plain_label(identity(info))
        title.setStyleSheet("font-size:18px;font-weight:700;")
        layout.addWidget(title)
        layout.addWidget(plain_label("仅覆盖勾选的位置。确认后按顺序逐张抓拍，未选照片保持不变。"))
        grid = QGridLayout()
        grid.setVerticalSpacing(8)
        self.boxes = {}
        for step in steps:
            box = QCheckBox(position(step))
            box.setFocusPolicy(Qt.FocusPolicy.StrongFocus if step.rep > 6 else Qt.FocusPolicy.NoFocus)
            self.boxes[step.rep, step.side] = box
            grid.addWidget(box, step.rep - 1, int(step.side == "side"))
            box.toggled.connect(self._update_count)
        add_positions(layout, grid, max(step.rep for step in steps))
        actions = QHBoxLayout()
        cancel = QPushButton("取消")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        self.confirm = QPushButton()
        self.confirm.setAutoDefault(False)
        self.confirm.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.confirm.clicked.connect(self.accept)
        self.confirm.setStyleSheet(
            "QPushButton:enabled {background:#ffb4b5;color:#50111c;font-weight:bold;padding:8px;}")
        actions.addWidget(cancel)
        actions.addWidget(self.confirm)
        layout.addLayout(actions)
        self._update_count()

    def positions(self):
        return {key for key, box in self.boxes.items() if box.isChecked()}

    def _update_count(self):
        count = len(self.positions())
        self.confirm.setEnabled(count > 0)
        self.confirm.setText(f"确认覆盖所选 {count} 个位置" if count else "请先选择重拍位置")
