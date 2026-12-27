"""外观只保存在当前系统用户的偏好中，与设备、照片和同步队列无关。"""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QObject, QPoint, QSettings, QSize, Qt, QTimer
from PyQt6.QtGui import QActionGroup, QKeySequence, QShortcut
from PyQt6.QtWidgets import QApplication, QMenu, QPushButton

from . import style
from .classic import style as original
from .controls import icon

NAMES = {"classic": "经典", "light": "现代浅色", "dark": "现代深色"}
PREFERENCE = "ui/appearance"


def preferred(settings: QSettings | None) -> str:
    name = settings.value(PREFERENCE, "light") if settings is not None else "light"
    return name if isinstance(name, str) and name in NAMES else "light"


def install(name: str):
    app = QApplication.instance()
    if app.property("captureAppearance") == name:
        expected = {"classic": original.DARK_QSS, "dark": style.DARK_QSS, "light": style.QSS}
        if app.styleSheet() == expected[name]:
            return
    # 在窗口冻结绘制期间先卸载旧 QSS，避免 Qt 对每层祖先重复派发样式变更。
    if app.styleSheet():
        app.setStyleSheet("")
    if name == "classic":
        app.setPalette(original.build_dark_palette())
        app.setStyleSheet(original.DARK_QSS)
    else:
        style.apply_modern(app, dark=name == "dark")
    app.setProperty("captureAppearance", name)


class _Menu(QMenu):
    def mousePressEvent(self, event):  # noqa: N802
        # 点击别处收起菜单时，不把同一次点击转交给菜单下方的拍照按钮。
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        super().mousePressEvent(event)


class AppearanceMenu(QObject):
    """仅在页签与数据源之间的空白区放置入口，不参与原布局的尺寸计算。"""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.button = QPushButton("外观", window.tabs)
        self.button.setObjectName("appearance")
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.setAccessibleName("切换界面外观")
        self.button.setIconSize(QSize(17, 17))
        self.button.clicked.connect(self.open)
        self.shortcut = QShortcut(QKeySequence("Alt+T"), window)
        self.shortcut.activated.connect(self.open)
        self.menu = _Menu(window)
        self.menu.aboutToHide.connect(self._closing)
        self.menu.setAccessibleName("界面外观")
        self.actions = {}
        group = QActionGroup(self.menu)
        group.setExclusive(True)
        for name, title in NAMES.items():
            item = self.menu.addAction(title)
            item.setCheckable(True)
            item.setData(name)
            group.addAction(item)
            self.actions[name] = item
        group.triggered.connect(self._choose)
        self.reflow = QTimer(self)
        self.reflow.setSingleShot(True)
        self.reflow.timeout.connect(self.place)
        window.tabs.installEventFilter(self)
        window.tabs.tabBar().installEventFilter(self)
        self.refresh()

    def refresh(self):
        w = self.window
        self.actions[w.appearance].setChecked(True)
        self.button.setToolTip(f"切换外观  Alt+T\n当前使用{NAMES[w.appearance]}")
        self.button.setAccessibleDescription(self.button.toolTip())
        if w.classic:
            fg, bg, selected, edge, active = "#d8d8d8", "#2b2b2b", "#3a3a3a", "#595959", "#f6b969"
            mark = "@classic"
        else:
            fg, bg, selected, edge, active = (style.color(key) for key in (
                style.SECONDARY, style.PAPER, style.ACTIVE_BG, style.FIELD_EDGE, style.ACTIVE_TEXT))
            mark = style.SECONDARY
        self.button.setIcon(icon("appearance", mark, 17))
        self.button.setStyleSheet(
            "QPushButton#appearance {padding:0; border:0; min-height:0; min-width:0;"
            f"background:transparent;color:{fg};font-size:13px;border-radius:5px;}}"
            f"QPushButton#appearance:hover, QPushButton#appearance:pressed {{background:{selected};}}")
        self.menu.setStyleSheet(
            f"QMenu {{background:{bg};color:{fg};border:1px solid {edge};padding:5px;}}"
            "QMenu::item {padding:8px 22px 8px 12px; min-width:96px; border-radius:4px;}"
            f"QMenu::item:selected {{background:{selected};color:{active};}}"
            f"QMenu::item:checked {{font-weight:600;color:{active};}}")
        w.tag_source.installEventFilter(self)
        # 新页眉的角落控件起初位于 (0, 0)。等页签和数据源排好再显示入口，
        # 避免慢速重绘时将上一种布局的按钮留在新控件上。
        self.button.hide()
        self.reflow.start(0)

    def eventFilter(self, obj, event):  # noqa: N802
        if event.type() in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show,
                            QEvent.Type.LayoutRequest):
            if (obj is not self.window.tabs and self.button.isVisible()
                    and obj.geometry().intersects(self.button.geometry())):
                self.button.hide()
            self.reflow.start(0)
        return False

    def place(self):
        w = self.window
        bar = w.tabs.tabBar().geometry()
        right = w.tag_source.geometry().left() - 8
        gap = right - bar.right() - 6
        width = 70 if gap >= 70 else 58 if gap >= 58 else 28
        if gap < width or bar.height() < 20:
            self.button.hide()
            return
        height = min(bar.height() - 4, 32)
        self.button.setText("外观" if width > 28 else "")
        self.button.setGeometry(right - width, bar.top() + (bar.height() - height) // 2,
                                width, height)
        self.button.show()
        self.button.raise_()

    def open(self):
        if QApplication.activeModalWidget() is not None or self.menu.isVisible():
            return
        self.actions[self.window.appearance].setChecked(True)
        if self.button.isVisible():
            anchor = self.button.mapToGlobal(QPoint(0, self.button.height() + 3))
        else:
            bar = self.window.tabs.tabBar()
            anchor = bar.mapToGlobal(QPoint(bar.width(), bar.height()))
        self.menu.popup(anchor)
        self.menu.setActiveAction(self.actions[self.window.appearance])

    def _closing(self):
        QTimer.singleShot(0, self._restore_keyboard)

    def _restore_keyboard(self):
        # Qt 弹出菜单关闭后可能短暂无活动窗口。仅在应用仍在前台时归还按键。
        if (self.window.isVisible() and not self.menu.isVisible()
                and QApplication.activeWindow() in (None, self.menu)
                and QApplication.activePopupWidget() is None
                and QApplication.activeModalWidget() is None
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
            self.window.activateWindow()

    def _choose(self, action):
        self.window.set_appearance(action.data())
        self.actions[self.window.appearance].setChecked(True)
