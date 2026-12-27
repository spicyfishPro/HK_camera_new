"""现代工作台的语义色和 Qt 样式。经典版独立使用 2.10 原始调色板。"""
from __future__ import annotations

import re
import sys

from PyQt6.QtGui import QColor, QPalette

# 图标、委托绘制与局部样式都引用角色，切换时不从已渲染的颜色反推含义。
ACCENT = "@accent"
PHOTO_MARK = "@photoMark"
PRIMARY = "@primary"
ON_PRIMARY = "@onPrimary"
INK = "@ink"
ERROR = "@error"
ERROR_BG = "@errorBg"
DANGER = "@danger"
PROGRESS = "@clock"
PROGRESS_BG = "@progressBg"
PROGRESS_TEXT = "@progressText"
SUCCESS = "@success"
SUCCESS_BG = "@successBg"
ACTIVE_BG = "@active"
ACTIVE_TEXT = "@strong"
PAPER = "@paper"
CANVAS = "@canvas"
SURFACE = "@surface"
BORDER = "@border"
MUTED = "@muted"
SECONDARY = "@secondary"
INACTIVE = "@inactive"
KEY_EDGE = "@keyEdge"
FIELD_EDGE = "@edge"

# 每行依次为现代浅色与现代深色。深色下分开控制蓝字、实底按钮和高亮。
_ROLES = {
    PAPER:           ("#FFFFFF", "#222530"),
    CANVAS:          ("#E8EBEF", "#14161D"),
    SURFACE:         ("#F3F5F8", "#2E303D"),
    "@choice":       ("#EDF0F5", "#171A23"),
    "@selected":     ("#FFFFFF", "#30476D"),
    "@input":        ("#FFFFFF", "#1A1D26"),
    "@status":       ("#F6F7FA", "#1C1F29"),
    "@disabled":     ("#E5E8EE", "#353946"),
    BORDER:          ("#D9DDE5", "#404554"),
    "@edge":         ("#828697", "#838C9F"),
    "@classic":      ("#d8d8d8", "#d8d8d8"),
    "@shade":        ("#AAB0BE", "#171A21"),
    INK:             ("#2E2F3B", "#F0F2F8"),
    SECONDARY:       ("#444857", "#D5DAE6"),
    MUTED:           ("#555968", "#B3BBCD"),
    INACTIVE:        ("#616574", "#A6AFC2"),
    ACCENT:          ("#3B63A8", "#A3C5FF"),
    PHOTO_MARK:      ("#3B63A8", "#3B63A8"),  # 同一照片上的蓝色标记不随窗口底色变亮。
    PRIMARY:         ("#3B63A8", "#446EB5"),
    ON_PRIMARY:      ("#FFFFFF", "#FFFFFF"),
    "@hover":        ("#315590", "#4B73BC"),
    "@pressed":      ("#274475", "#345899"),
    "@focus":        ("#0B101F", "#E1EBFF"),
    KEY_EDGE:        ("#CEDFFB", "#DCE9FF"),
    ACTIVE_BG:       ("#EBF1FB", "#263959"),
    ACTIVE_TEXT:     ("#2C4E8A", "#BDD6FF"),
    "@subtle":       ("#F3F6FC", "#303E55"),
    "@pressShade":   ("#DCE6F8", "#364C70"),
    "@inputFocus":   ("#F7F9FE", "#222F46"),
    SUCCESS:         ("#106A49", "#78D5A8"),
    SUCCESS_BG:      ("#E1F3E9", "#1D4037"),
    PROGRESS:        ("#897263", "#F1BF92"),
    PROGRESS_BG:     ("#FEEDDD", "#493629"),
    PROGRESS_TEXT:   ("#635143", "#FFDBB9"),
    ERROR:           ("#9A1F2C", "#FFA4AF"),
    ERROR_BG:        ("#FBECEF", "#502934"),
    DANGER:          ("#9A1F2C", "#AC3247"),
    "@dangerhover":  ("#801924", "#BC3950"),
    "@dangerpressed": ("#661421", "#912336"),
    "@dangerDim":    ("#F7EFF1", "#432D38"),
    "@dangerInk":    ("#785961", "#DDB2BD"),
    "@dangerLine":   ("#EFDCE0", "#664352"),
}
LIGHT = {key: pair[0] for key, pair in _ROLES.items()}
DARK = {key: pair[1] for key, pair in _ROLES.items()}
_current = LIGHT
_TOKEN = re.compile(r"@[a-zA-Z]+")


def color(role: str) -> str:
    return _current[role]


def _render(template: str, colors: dict[str, str]) -> str:
    return _TOKEN.sub(lambda m: colors[m[0]], template)


def themed(widget, template: str):
    """仅保存可信的样式模板。文字、文件路径和照片均不经过替换。"""
    widget._theme_sheet = template
    sheet = _render(template, _current)
    if widget.styleSheet() != sheet:
        widget.setStyleSheet(sheet)


def canvas(view):
    view._theme_canvas = True
    view.setBackgroundBrush(QColor(color(CANVAS)))


def build_palette(colors=LIGHT) -> QPalette:
    palette = QPalette()
    for key, role in {
        "Window": PAPER, "WindowText": INK, "Base": "@input",
        "AlternateBase": SURFACE, "ToolTipBase": INK, "ToolTipText": PAPER,
        "Text": INK, "Button": PAPER, "ButtonText": INK,
        "BrightText": ON_PRIMARY, "Highlight": PRIMARY, "HighlightedText": ON_PRIMARY,
        "PlaceholderText": INACTIVE, "Link": ACCENT, "Mid": "@edge",
        "Accent": PRIMARY, "LinkVisited": ACTIVE_TEXT,
        "Light": SURFACE, "Dark": "@shade", "Shadow": MUTED,
    }.items():
        palette.setColor(getattr(QPalette.ColorRole, key), QColor(colors[role]))
    for key in ("Text", "WindowText", "ButtonText"):
        palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, key),
                         QColor(colors[INACTIVE]))
    for role in (QPalette.ColorRole.Base, QPalette.ColorRole.Button):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors[SURFACE]))
    return palette


def font_families(default: str) -> str:
    """优先使用平台现有的中文字体，避免 Cocoa 解析缺失的 Windows 字体别名。"""
    return '"PingFang SC", "Helvetica Neue", sans-serif' if sys.platform == "darwin" else default


_TEMPLATE = """
* {
    font-family: @fontFamilies;
    font-size: 14px;
    color: @ink;
    selection-background-color: @primary;
    selection-color: @onPrimary;
}
QWidget#rail, QWidget#gallery, QWidget#tools, QStackedWidget#pages, QDialog {
    background: @paper;
}
QFrame#detailPopup { background: @paper; border: 1px solid @edge; }
QWidget#detailFields { background: @paper; }
QLabel { background: transparent; border: none; }
QLabel#section { font-size: 17px; font-weight: 600; }
QLabel#brand { font-size: 19px; font-weight: 700; color: @ink; }
QLabel#muted { font-size: 13px; color: @muted; }
QLabel#note { font-size: 12px; color: @muted; }
QLabel#code { font-size: 29px; font-weight: 700; }
QLabel#name { font-size: 16px; font-weight: 500; color: @secondary; }
QLabel#file { font-size: 13px; color: @secondary; }
QLabel#activeCount { font-size: 16px; font-weight: 600; color: @ink; }
QFrame#rule { background: @border; border: none; max-height: 1px; min-height: 1px; }
QWidget#stage { background: @canvas; }
QWidget#previewBar { background: transparent; }
QWidget#choice { background: @choice; border-radius: 8px; }
QTabWidget::pane { border: none; border-top: 1px solid @border; background: @paper; }
QTabWidget#modeTabs::pane { border-top: 1px solid @border; }
QTabBar::tab {
    padding: 10px 12px;
    border: none;
    border-bottom: 3px solid transparent;
    color: @muted;
    font-weight: 500;
}
QTabBar#modeBar::tab { font-size: 15px; min-height: 33px; padding: 10px 19px; }
QTabBar::tab:hover { background: @subtle; color: @accent; }
QTabBar::tab:focus { background: @active; }
QTabBar::tab:selected { color: @accent; border-bottom-color: @accent; font-weight: 600; }
QTabBar::tab:disabled { color: @inactive; }
QGroupBox {
    border: none;
    border-top: 1px solid @border;
    margin-top: 14px;
    padding-top: 14px;
    font-size: 15px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin; subcontrol-position: top left;
    top: 1px; padding: 0 9px 0 0; background: @paper; color: @ink;
}
QPushButton {
    background: @paper; color: @ink; border: 1px solid @edge;
    border-radius: 6px; padding: 5px 11px; min-height: 21px;
    font-weight: 500;
}
QPushButton:hover { background: @subtle; border-color: @accent; color: @strong; }
QPushButton:pressed { background: @pressShade; border-color: @accent; }
QPushButton:checked { background: @active; color: @strong; border-color: @accent; }
QPushButton:disabled { background: @surface; border-color: @border; color: @inactive; }
QPushButton:focus { border: 1px solid @accent; background: @active; }
QPushButton[role="quiet"], QPushButton[role="tool"], QPushButton[role="link"] {
    padding: 4px 7px; font-size: 13px; color: @secondary; border: 1px solid transparent;
    background: transparent;
}
QPushButton[role="tool"] { padding: 3px 5px; min-width: 18px; }
QPushButton[role="link"] { color: @accent; font-weight: 600; }
QPushButton[role="quiet"]:hover, QPushButton[role="tool"]:hover, QPushButton[role="link"]:hover {
    background: @active; color: @accent;
}
QPushButton[role="quiet"]:checked, QPushButton[role="tool"]:checked {
    background: @paper; color: @accent;
}
QPushButton[role="quiet"]:focus, QPushButton[role="tool"]:focus, QPushButton[role="link"]:focus {
    border: 1px solid @accent; background: @active;
}
QPushButton[role="quiet"]:disabled, QPushButton[role="tool"]:disabled, QPushButton[role="link"]:disabled {
    background: transparent; color: @inactive;
}
QPushButton[role="segment"] {
    padding: 5px 6px; min-height: 23px; color: @secondary; background: transparent;
    border-radius: 6px; border: 1px solid transparent;
}
QPushButton[role="segment"]:hover { background: @subtle; }
QPushButton[role="segment"]:checked {
    border-color: @accent; background: @selected; color: @accent; font-weight: 600;
}
QPushButton[role="segment"]:disabled:!checked { color: @inactive; }
QPushButton[role="segment"]:focus { border: 2px solid @strong; }
QPushButton[role="primary"], QPushButton#shutter {
    color: @onPrimary; background: @primary; font-weight: 600; border: 1px solid @primary;
}
QPushButton#shutter { font-size: 20px; min-height: 44px; max-height: 44px; border-radius: 9px; }
QPushButton[role="primary"]:hover, QPushButton#shutter:hover {
    background: @hover; border-color: @hover;
}
QPushButton[role="primary"]:pressed, QPushButton#shutter:pressed { background: @pressed; border-color: @pressed; }
QPushButton[role="primary"]:focus, QPushButton#shutter:focus { border: 2px solid @focus; }
QPushButton[role="primary"]:focus:hover, QPushButton#shutter:focus:hover,
QPushButton[role="primary"]:focus:pressed, QPushButton#shutter:focus:pressed { border: 2px dashed white; }
QPushButton[role="primary"]:disabled, QPushButton#shutter:disabled {
    background: @disabled; border: 1px solid @border; color: @muted;
}
QPushButton[role="danger"] { color: @onPrimary; background: @danger; border-color: @danger; }
QPushButton[role="danger"]:hover { background: @dangerhover; border-color: @dangerhover; }
QPushButton[role="danger"]:pressed { background: @dangerpressed; }
QPushButton[role="danger"]:focus { border: 2px dashed white; }
QPushButton[role="danger"]:disabled { background: @dangerDim; color: @dangerInk; border-color: @dangerLine; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background: @input; border: 1px solid @edge; padding: 4px 7px;
    color: @ink; min-height: 22px; border-radius: 5px;
}
QComboBox { padding-right: 12px; }
ChoiceBox::drop-down { border: none; width: 20px; background: transparent; }
IntegerBox::up-button, IntegerBox::down-button, DecimalBox::up-button, DecimalBox::down-button { border: none; width: 18px; background: transparent; }
IntegerBox::up-button:hover, IntegerBox::down-button:hover, DecimalBox::up-button:hover, DecimalBox::down-button:hover { background: @active; }
QAbstractSpinBox { padding-right: 16px; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid @accent; background: @inputFocus;
}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    background: @surface; border-color: @border; color: @muted;
}
QCheckBox { spacing: 8px; }
QCheckBox::indicator:unchecked { background: @paper; border: 1px solid @edge; border-radius: 2px; }
QCheckBox::indicator:unchecked:focus, QCheckBox::indicator:unchecked:hover {
    background: @active; border-color: @accent;
}
QCheckBox::indicator:unchecked:disabled { background: @surface; border-color: @edge; }
QCheckBox:focus { color: @strong; background: @active; }
QCheckBox:disabled { color: @inactive; }
QComboBox QAbstractItemView, QListWidget {
    border: 1px solid @edge; background: @paper; color: @ink;
    selection-background-color: @active; selection-color: @strong;
}
QListWidget { padding: 2px; border-radius: 6px; }
QListWidget::item { padding: 6px; }
QComboBox QAbstractItemView::item { padding: 4px 6px; min-height: 22px; }
QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { width: 9px; background: transparent; margin: 0; }
QScrollBar::handle:vertical { background: @edge; border-radius: 4px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: @muted; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QSplitter::handle { background: @border; }
QSplitter::handle:hover { background: @accent; }
QStatusBar { border-top: 1px solid @border; background: @status; font-size: 12px; color: @muted; }
QStatusBar::item { border: none; }
QStatusBar QLabel { color: @muted; padding: 0 8px; font-size: 12px; }
QToolTip { color: @paper; background: @ink; padding: 6px 9px; border: none; }
"""


_TEMPLATE = _TEMPLATE.replace(
    "@fontFamilies", font_families('"Microsoft YaHei UI", "PingFang SC", "Segoe UI", sans-serif')
)
QSS = _render(_TEMPLATE, LIGHT)
DARK_QSS = _render(_TEMPLATE, DARK)


def build_dark_palette():
    return build_palette(DARK)


def apply_modern(app, *, dark: bool):
    """在 Qt 主线程原位换色。自绘项之后按当前角色取色，不重置拍摄控件。"""
    global _current
    _current = DARK if dark else LIGHT
    app.setPalette(build_palette(_current))
    app.setStyleSheet(DARK_QSS if dark else QSS)
    from .controls import set_symbol
    for widget in app.allWidgets():
        if hasattr(widget, "_theme_sheet"):
            themed(widget, widget._theme_sheet)
        if hasattr(widget, "_theme_symbol"):
            set_symbol(widget, *widget._theme_symbol)
        if hasattr(widget, "_theme_canvas"):
            canvas(widget)
