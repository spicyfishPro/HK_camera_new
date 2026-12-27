"""桌面端共享的图标和可收缩文本控件。无需图标字体或外部文件。"""
from __future__ import annotations

from functools import lru_cache

from PyQt6.QtCore import QEvent, QPoint, QPointF, QSize, Qt, QTimer
from PyQt6.QtGui import QIcon, QPainter, QPixmap, QTextLayout, QTextOption
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFrame, QLabel, QPushButton, QSizePolicy,
    QGridLayout, QHBoxLayout, QScrollArea, QSpinBox, QStyle, QStyleOptionComboBox,
    QStyleOptionSpinBox, QToolTip, QVBoxLayout, QWidget,
)

from .style import ACCENT, INACTIVE, INK, MUTED, ON_PRIMARY, color as resolve

# 24 单位坐标的原创线图，使用相同线宽、圆角和箭头。
_GLYPHS = {
    "appearance": '<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18Z" fill="currentColor" stroke="none"/>',
    "brand": '<path d="M8 2H3a1 1 0 0 0-1 1v5m14-6h5a1 1 0 0 1 1 1v5M2 16v5a1 1 0 0 0 1 1h5m14-6v5a1 1 0 0 1-1 1h-5M12 19v-9m0 0Q8 7 12 4q4 3 0 6Zm0 4Q7 14 7 9q5 0 5 5Zm0 0q5 0 5-5-5 0-5 5Zm0 4q-5 0-5-4m5 4q5 0 5-4"/>',
    "wheat": '<path d="M12 22V8m0 1Q7 5 12 2q5 3 0 7ZM12 13Q6 13 6 7q6 0 6 6Zm0 0q6 0 6-6-6 0-6 6Zm0 6q-6 0-6-6 6 0 6 6Zm0 0q6 0 6-6-6 0-6 6Z"/>',
    "grain": '<ellipse cx="8" cy="7.5" rx="3.4" ry="5" transform="rotate(38 8 7.5)"/><ellipse cx="16.5" cy="14.8" rx="3.7" ry="5.7" transform="rotate(36 16.5 14.8)"/><path d="M4 15q0 6 6 6"/>',
    "live": '<circle cx="12" cy="12" r="5" fill="currentColor" stroke="none"/>',
    "settings": '<path d="M3 6h3m4 0h11M3 12h10m4 0h4M3 18h5m4 0h9"/><circle cx="8" cy="6" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="10" cy="18" r="2"/>',
    "camera": '<path d="M3 7h4l2-3h6l2 3h4q1 0 1 2v9q0 2-2 2H4q-2 0-2-2V9q0-2 1-2Z"/><circle cx="12" cy="13" r="4"/>',
    "fit": '<path d="M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5"/><rect x="8" y="8" width="8" height="8" rx="1"/>',
    "qr": '<path d="M3 9V4a1 1 0 0 1 1-1h5m6 0h5a1 1 0 0 1 1 1v5M3 15v5q0 1 1 1h5m6 0h5q1 0 1-1v-5M2 12h20"/><path d="M7 7h2v2H7zm8 0h2v2h-2zm-8 8h2v2H7zm8 0v2h2"/>',
    "edit": '<path d="m4 16 12-12a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L8 20l-5 1 1-5Zm10-10 4 4m-5 10h8"/>',
    "folder": '<path d="M2 17V6q0-2 2-2h5l2 3h8q2 0 2 2v2H6l-3 8h16l3-8"/>',
    "refresh": '<path d="M4 10a8 8 0 0 1 14-4l2 3m0-5v5h-5M20 14a8 8 0 0 1-14 4l-2-3m0 5v-5h5"/>',
    "locate": '<circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="2"/><path d="M12 2v3m0 14v3M2 12h3m14 0h3"/>',
    "close": '<path d="M6 6l12 12M6 18 18 6"/>',
    "check": '<path d="m5 12 4.5 4.5L19 7"/>',
    "warn": '<path d="m10.3 4-8 14Q1 21 4 21h16q3 0 1.7-3l-8-14q-1.7-2.8-3.4 0ZM12 9v5m0 3v.15"/>',
    "panel": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16m7-11-3 3 3 3"/>',
    "pictures": '<rect x="6" y="3" width="15" height="15" rx="2"/><path d="M3 7v12q0 2 2 2h12M6 14l5-4 3 3 2-2 5 4"/><circle cx="16" cy="7.5" r="1.3"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "lock": '<rect x="4.5" y="10" width="15" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
    "up": '<path d="m6 15 6-6 6 6"/>',
    "down": '<path d="m6 9 6 6 6-6"/>',
    "play": '<path d="M6 4v16l14-8Z"/>',
    "stop": '<rect x="5" y="5" width="14" height="14" rx="2" fill="currentColor"/>',
    "next": '<path d="M4 12h16m-6-6 6 6-6 6"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.3"/>',
}


def icon(name: str, color: str = MUTED, size: int = 18) -> QIcon:
    disabled = resolve(MUTED) if name == "camera" and color == ON_PRIMARY else ""
    return _render_icon(name, resolve(color), size, disabled)


@lru_cache(maxsize=160)
def _render_icon(name: str, color: str, size: int, disabled: str = "") -> QIcon:
    data = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
            f'fill="none" color="{color}" stroke="{color}" stroke-linecap="round" '
            f'stroke-linejoin="round" stroke-width="1.8">{_GLYPHS[name]}</svg>')
    renderer = QSvgRenderer(data.encode())
    pix = QPixmap(size * 3, size * 3)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    renderer.render(painter)
    painter.end()
    pix.setDevicePixelRatio(3)
    result = QIcon(pix)
    result.addPixmap(pix, QIcon.Mode.Active)
    if disabled:
        result.addPixmap(_render_icon(name, disabled, size).pixmap(QSize(size, size), 2.0),
                         QIcon.Mode.Disabled)
    return result


def label(text="", name="muted"):
    control = QLabel(text)
    control.setTextFormat(Qt.TextFormat.PlainText)
    control.setObjectName(name)
    return control


def set_symbol(control, name, color=MUTED, size=18, scale=2.0):
    """记住图标的语义，切换时只重新绘制应用图标，绝不改写照片。"""
    control._theme_symbol = (name, color, size, scale)
    if isinstance(control, QLabel):
        if name:
            control.setPixmap(icon(name, color, size).pixmap(QSize(size, size), scale))
        else:
            control.clear()
    else:
        control.setIcon(icon(name, color, size))


def glyph(name, color=ACCENT, size=18):
    control = QLabel()
    control.setFixedSize(size, size)
    set_symbol(control, name, color, size)
    return control


def button(text, *, symbol="", role="quiet", tip="", color=INK, size=17):
    control = QPushButton(text)
    control.setProperty("role", role)
    if symbol:
        set_symbol(control, symbol, color, size)
        control.setIconSize(QSize(size, size))
    if tip:
        control.setToolTip(tip)
    control.setAccessibleName(text or tip)
    return control


def rule():
    line = QFrame()
    line.setObjectName("rule")
    line.setFrameShape(QFrame.Shape.HLine)
    return line


class WrappingLabel(QLabel):
    """长编号可以在任意字符处折行，Qt 保留未插入换行的完整原文。"""

    def __init__(self, text="", name=""):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setObjectName(name)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def _lines(self, width):
        layout = QTextLayout(self.text().replace("\n", "\u2028"), self.font())
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        height = 0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(1, width - 1))
            line.setPosition(QPointF(0, height))
            height += line.height()
        layout.endLayout()
        return layout, int(height + .99)

    def heightForWidth(self, width):  # noqa: N802
        return self._lines(width)[1]

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        layout, height = self._lines(self.width())
        layout.draw(painter, QPointF(0, max(0, (self.height() - height) / 2)))


class _DetailPopup(QFrame):
    """只读详情由 Qt 管理焦点和点外关闭，关闭的那次点击不会落到快门上。"""

    def __init__(self, anchor, title, rows):
        super().__init__(anchor, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setAccessibleName(title)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setObjectName("detailPopup")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(17, 12, 13, 16)
        layout.setSpacing(11)
        head = QHBoxLayout()
        head.addWidget(label(title, "section"), 1)
        close = button("", symbol="close", role="tool", tip="关闭详情 (Esc)")
        close.setAutoDefault(False)
        close.clicked.connect(self.close)
        head.addWidget(close)
        layout.addLayout(head)
        layout.addWidget(rule())
        fields = QWidget()
        fields.setObjectName("detailFields")
        grid = QGridLayout(fields)
        grid.setContentsMargins(0, 0, 4, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        for i, (key, value) in enumerate(rows):
            name = label(key)
            if anchor.selectable:
                # 设备编号与公钥指纹需要保留原生选择和复制能力。
                text = label(value, "")
                text.setWordWrap(True)
                text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                             | Qt.TextInteractionFlag.TextSelectableByKeyboard)
                text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            else:
                text = WrappingLabel(value)
            text.setAccessibleName(f"{key}  {value}")
            name.setBuddy(text)
            grid.addWidget(name, i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(text, i, 1)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidgetResizable(True)
        scroll.setAccessibleName(title)
        scroll.setWidget(fields)
        layout.addWidget(scroll)
        self.ensurePolished()
        screen = anchor.screen().availableGeometry().adjusted(8, 8, -8, -8)
        width = min(444 if anchor.selectable else 342, screen.width())
        height = min(356, max(100, screen.height() - 100), grid.heightForWidth(width - 30) + 4)
        scroll.setFixedHeight(height)
        scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus if height < grid.heightForWidth(width - 30)
                              else Qt.FocusPolicy.NoFocus)
        self.setFixedSize(width, layout.sizeHint().height())
        point = anchor.mapToGlobal(QPoint(anchor.width(), anchor.height() + 5))
        x = max(screen.left(), min(point.x() - width, screen.right() - width + 1))
        y = point.y()
        if y + self.height() > screen.bottom() + 1:
            y -= self.height() + anchor.height() + 10
        self.move(x, max(screen.top(), y))

    def hideEvent(self, event):  # noqa: N802
        super().hideEvent(event)
        # 等本轮窗口激活事件处理完再归还键盘，避免关闭后空格仍送给已隐藏的弹层。
        QTimer.singleShot(0, self._restore_owner)

    def _restore_owner(self):
        owner = self.parentWidget().window()
        if (owner.isVisible() and not self.isVisible()
                and QApplication.activeWindow() in (None, self, owner)
                and QApplication.activePopupWidget() is None
                and QApplication.activeModalWidget() in (None, owner)
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
            owner.activateWindow()

    def mousePressEvent(self, event):  # noqa: N802
        # Qt 在新点击开始时会清除此标志。
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        super().mousePressEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            event.accept()
        else:
            super().keyPressEvent(event)


class InfoButton(QPushButton):
    """圆圈 i 可悬停速查，也可用鼠标或键盘展开完整字段。"""

    def __init__(self, title, *, selectable=False):
        super().__init__()
        self.title = title
        self.selectable = selectable
        self.rows = ()
        self.panel = None
        self.setProperty("role", "tool")
        set_symbol(self, "info", MUTED, 19)
        self.setIconSize(QSize(19, 19))
        self.setFixedSize(32, 32)
        self.setAutoDefault(False)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName("查看" + title)
        self.clicked.connect(self.open_details)
        self.hide()

    def set_details(self, rows=()):
        fields = tuple((k, str(v)) for k, v in rows if v is not None and v != "")
        if self.rows != fields and self.panel is not None:
            self.panel.close()
            self.panel.deleteLater()
            self.panel = None
        self.rows = fields
        tip = "\n".join(f"{key}    {value}" for key, value in fields)
        self.setToolTip(tip)
        self.setAccessibleDescription(tip)
        self.setVisible(bool(fields))

    def hideEvent(self, event):  # noqa: N802
        if self.panel is not None:
            self.panel.close()
        super().hideEvent(event)

    def open_details(self):
        if not self.rows:
            return
        QToolTip.hideText()
        current = QApplication.activePopupWidget()
        if isinstance(current, _DetailPopup):
            current.close()
        if self.panel is not None:
            self.panel.deleteLater()
        self.panel = _DetailPopup(self, self.title, self.rows)
        self.panel.show()
        self.panel.setFocus(Qt.FocusReason.PopupFocusReason)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
        else:
            super().keyPressEvent(event)


class FittingLabel(QLabel):
    """只在绘制时省略。完整原文保留给辅助功能、提示和已有调用者。"""
    def __init__(self, text="", name="muted", *, middle=False):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setObjectName(name)
        self.elide = Qt.TextElideMode.ElideMiddle if middle else Qt.TextElideMode.ElideRight
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text):  # noqa: N802
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text().replace("\n", "  "), self.elide, rect.width())
        painter.drawText(rect, int(self.alignment()) | int(Qt.TextFlag.TextSingleLine), text)


class _FocusWheel:
    """参数栏滚动经过输入框时不改值，选中输入框后仍可滚轮微调。"""

    def __init__(self, *args):
        super().__init__(*args)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):  # noqa: N802
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()

    def _arrow(self, option, control, part, name, size=16):
        box = self.style().subControlRect(control, option, part, self)
        if not box.isValid():
            return
        painter = QPainter(self)
        color = MUTED if self.isEnabled() else INACTIVE
        center = box.center()
        icon(name, color, size).paint(painter, center.x() - size//2,
                                      center.y() - size//2, size, size)
        painter.end()


class ChoiceBox(_FocusWheel, QComboBox):
    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        self._arrow(option, QStyle.ComplexControl.CC_ComboBox,
                    QStyle.SubControl.SC_ComboBoxArrow, "down")


class _StepArrows(_FocusWheel):
    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        self._arrow(option, QStyle.ComplexControl.CC_SpinBox,
                    QStyle.SubControl.SC_SpinBoxUp, "up", 13)
        self._arrow(option, QStyle.ComplexControl.CC_SpinBox,
                    QStyle.SubControl.SC_SpinBoxDown, "down", 13)


class IntegerBox(_StepArrows, QSpinBox):
    pass


class DecimalBox(_StepArrows, QDoubleSpinBox):
    pass
