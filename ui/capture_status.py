"""两页共用的常驻提示和按位置重拍对话框。"""
from .repetitions import add_positions
from core.custom_material import CustomMaterial

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from .controls import WrappingLabel, set_symbol
from .style import themed
from .style import (
    ACTIVE_BG, ACTIVE_TEXT, ERROR, ERROR_BG, PROGRESS_BG, PROGRESS_TEXT,
    SECONDARY, SUCCESS, SUCCESS_BG, SURFACE,
)

COLORS = {
    "waiting": (SURFACE, SECONDARY, "info"),
    "reading": (PROGRESS_BG, PROGRESS_TEXT, "clock"),
    "ready": (ACTIVE_BG, ACTIVE_TEXT, "camera"),
    "locked": (ACTIVE_BG, ACTIVE_TEXT, "lock"),
    "complete": (SUCCESS_BG, SUCCESS, "check"),
    "error": (ERROR_BG, ERROR, "warn"),
}


def position(step):
    return f"Rep{step.rep}" + {"front": " 正面", "side": " 侧面", "": ""}[step.side]


def pending_positions(steps):
    """只合并缺拍面完全相同且编号连续的 Rep，保留中间已拍的缺口。"""
    by_rep = {}
    for step in steps:
        by_rep.setdefault(step.rep, set()).add(step.side)
    groups = []
    for rep, sides in sorted(by_rep.items()):
        if groups and groups[-1][1] + 1 == rep and groups[-1][2] == sides:
            groups[-1] = (groups[-1][0], rep, sides)
        else:
            groups.append((rep, rep, sides))
    labels = []
    for first, last, sides in groups:
        numbers = f"Rep{first}" if first == last else f"Rep{first}–{last}"
        face = ("正面和侧面" if len(sides) == 2 else "正面" if "front" in sides
                else "侧面" if "side" in sides else "")
        labels.append(f"{numbers} {face}".strip())
    return "、".join(labels)


def identity(info):
    if isinstance(info, CustomMaterial):
        return f"{info.accession_no}（群体 {info.population_name}，仅本机）"
    return f"{info.accession_no}（第 {info.row_no} 行，{info.code}）"


def plain_label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


class CaptureStatus(QFrame):
    """快门上方的操作提示。长编号和完整缺口列表可独立滚动。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("captureStatus")
        self.kind = ""
        self._last = None
        self.title = WrappingLabel()
        self.detail = WrappingLabel()
        self.mark = QLabel()
        self.mark.setFixedSize(20, 20)
        self.action, self.cancel = QPushButton(), QPushButton()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        body = QWidget()
        body.setObjectName("statusBody")
        text = QGridLayout(body)
        text.setContentsMargins(0, 0, 0, 0)
        text.setHorizontalSpacing(6)
        text.setVerticalSpacing(5)
        text.addWidget(self.mark, 0, 0, Qt.AlignmentFlag.AlignTop)
        text.addWidget(self.title, 0, 1)
        text.addWidget(self.detail, 1, 0, 1, 2)
        text.setColumnStretch(1, 1)
        self.note = QScrollArea()
        self.note.setWidgetResizable(True)
        self.note.setAccessibleName("拍摄提示详情")
        self.note.setFrameShape(QFrame.Shape.NoFrame)
        self.note.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.note.setWidget(body)
        self.note.setStyleSheet("QScrollArea, QScrollArea > QWidget, QWidget#statusBody {background:transparent;}")
        self.note.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        buttons.setSpacing(7)
        for control in (self.cancel, self.action):
            control.setAutoDefault(False)
            control.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            control.setMinimumHeight(34)
            buttons.addWidget(control)
        self.actions = QWidget()
        buttons.setContentsMargins(0, 0, 0, 0)
        self.actions.setLayout(buttons)
        layout.addWidget(self.actions)
        self.hide()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._measure()

    def _measure(self):
        width = max(205, self.width() - 32)
        height = self.note.widget().layout().heightForWidth(width)
        self.note.setFocusPolicy(Qt.FocusPolicy.StrongFocus if height + 2 > 164
                                 else Qt.FocusPolicy.NoFocus)
        height = min(164, max(49, height + 2))
        if self.note.height() != height or self.note.maximumHeight() != height:
            self.note.setFixedHeight(height)

    def present(self, kind, title, detail, action="", cancel="", *, position_text=False):
        data = kind, title, detail, action, cancel, position_text
        if data == self._last and not self.isHidden():
            return
        role = "danger" if kind == "error" and cancel else "primary"
        changed = (self.kind != kind or self._last is None or self._last[-1] != position_text
                   or self.action.property("role") != role)
        self._last = data
        if changed:
            # 锁定材料可以继续拍摄，而核对快门、后台写入时仍在等待。
            display = "reading" if kind == "locked" and not position_text else kind
            bg, fg, symbol = COLORS[display]
            self.kind = kind
            themed(self, f"QFrame#captureStatus {{ background:{bg}; border-radius:9px; }}")
            set_symbol(self.mark, symbol, fg, 20, 1.0)
            size = 14 if position_text else 16
            themed(self.title, f"color:{fg};font-size:{size}px;font-weight:600;")
            themed(self.detail, f"color:{fg};font-size:25px;font-weight:700;" if position_text
                                      else f"color:{fg};font-size:14px;")
            # 操作按钮不继承结果色。提前切换有风险，重拍选位、重试等使用主色。
            self.action.setProperty("role", role)
            self.action.setStyleSheet("padding:5px 7px; font-weight:600; font-size:13px;")
            self.cancel.setStyleSheet("padding:5px 7px; font-size:13px;")
        self.title.setText(title)
        self.detail.setText(detail)
        self.setAccessibleName(title + "，" + detail)
        for control, value in ((self.action, action), (self.cancel, cancel)):
            control.setText(value)
            control.setVisible(bool(value))
        self.actions.setVisible(bool(action or cancel))
        self.note.verticalScrollBar().setValue(0)
        self.show()
        self._measure()
        QTimer.singleShot(0, self._measure)


class RetakeDialog(QDialog):
    def __init__(self, parent, info, steps):
        super().__init__(parent)
        self.setWindowTitle("确认覆盖重拍")
        self.setMinimumWidth(490)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(16)
        title = plain_label("选择重拍位置")
        title.setStyleSheet("font-size:18px;font-weight:700;")
        layout.addWidget(title)
        layout.addWidget(WrappingLabel(identity(info)))
        layout.addWidget(plain_label("确认后按顺序逐张抓拍。新照片保存成功后才会替换原图，未勾选的位置保持不变。"))
        grid = QGridLayout()
        grid.setVerticalSpacing(8)
        self.boxes = {}
        for step in steps:
            box = QCheckBox(position(step))
            box.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            box.setMinimumHeight(28)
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
        self.confirm.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.confirm.clicked.connect(self.accept)
        self.confirm.setProperty("role", "danger")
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
