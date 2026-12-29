"""主窗口 — 麦穗采集 / 籽粒采集 两个 tab。"""
from __future__ import annotations

import logging
import time

from PyQt6.QtGui import QGuiApplication, QIcon
from PyQt6.QtCore import QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QMainWindow, QTabWidget, QStatusBar, QWidget

from .appearance import AppearanceMenu, NAMES, PREFERENCE, install, preferred
from .classic.tag_source_bar import TagSourceBar as ClassicTagSourceBar
from .controls import FittingLabel, glyph, icon, label
from .style import ACCENT, MUTED

from .capture_widget import CaptureWidget
from .camera_handoff import CameraHandoff
from .update_controller import UpdateController
from .tag_source_bar import TagSourceBar
from core.capture_pipeline import CapturePipeline
from core.build_info import APP_VERSION
from core.camera import CameraError
from core.paths import ROOT_USER
from core.progress_sync import SyncService
from core.device_auth import DeviceClient

log = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    capture_event = pyqtSignal(object)
    def __init__(self, *, reporter=None, settings=None, windows_mvs_problem=""):
        super().__init__()
        self._preferences = settings
        self.appearance = preferred(settings)
        install(self.appearance)
        self.setWindowTitle(f"RGB Capture {APP_VERSION}")
        # 自适应屏幕:取可用区域的 90%(上限 1600×900),不超过屏幕,居中。
        # 控制栏已包进滚动区,矮屏也能完整访问所有控件。
        self.setMinimumSize(1000, 600)
        self._fit_to_screen()

        self.tabs = QTabWidget()
        self.tabs.setObjectName("modeTabs")
        self.tabs.tabBar().setObjectName("modeBar")
        self.reporter = reporter if reporter is not None else SyncService(ROOT_USER / 'capture-progress', device=DeviceClient())
        self.pipeline = CapturePipeline(self.capture_event.emit, primary_saved=self.reporter.record)
        self.wheat_tab = CaptureWidget(mode="wheat", pipeline=self.pipeline, reporter=self.reporter,
                                       classic=self.classic, preferences=settings)
        self.grain_tab = CaptureWidget(mode="grain", pipeline=self.pipeline, reporter=self.reporter,
                                       classic=self.classic, preferences=settings)
        self.capture_event.connect(self.wheat_tab._on_pipeline_event)
        self.capture_event.connect(self.grain_tab._on_pipeline_event)
        self._close_timer = QTimer(self)
        self._close_timer.setInterval(200)
        self._close_timer.timeout.connect(self._continue_close)
        self.wheat_tab.bearer_key_changed.connect(
            self.grain_tab.set_bearer_key
        )
        self.grain_tab.bearer_key_changed.connect(
            self.wheat_tab.set_bearer_key
        )
        self.tabs.addTab(self.wheat_tab, "麦穗采集")
        self.tabs.addTab(self.grain_tab, "籽粒采集")
        self.brand = None
        self._make_header()
        for tab in (self.wheat_tab, self.grain_tab):
            tab.tag_lock_changed.connect(self._refresh_tag_lock)
        self.setCentralWidget(self.tabs)
        if self.tag_source.registration:
            self._apply_tag_source()

        self._windows_mvs_problem = windows_mvs_problem
        self._make_status_bar()

        self._startup_started = False
        self._auto_connect_active = False
        self._auto_connect_deadline = 0.0
        self._auto_stream_target = None
        self._auto_connect_timer = QTimer(self)
        self._auto_deadline_timer = QTimer(self)
        self._auto_stream_timer = QTimer(self)
        for timer in (self._auto_connect_timer, self._auto_deadline_timer, self._auto_stream_timer):
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._auto_connect_timer.timeout.connect(self._try_auto_connect)
        self._auto_deadline_timer.timeout.connect(self._expire_auto_connect)
        self._auto_stream_timer.timeout.connect(self._start_auto_stream)
        for tab in (self.wheat_tab, self.grain_tab):
            tab.device_control_requested.connect(self._cancel_auto_connect)
        self.handoff = CameraHandoff(self)
        self.updates = UpdateController(self)
        self.appearance_menu = AppearanceMenu(self)

    @property
    def classic(self):
        return self.appearance == "classic"

    def _tab_icons(self):
        for index, symbol in enumerate(("wheat", "grain")):
            if self.classic:
                self.tabs.setTabIcon(index, QIcon())
                continue
            tab_icon = QIcon(icon(symbol, MUTED, 21))
            active = icon(symbol, ACCENT, 21).pixmap(QSize(21, 21), 2.0)
            tab_icon.addPixmap(active, QIcon.Mode.Normal, QIcon.State.On)
            self.tabs.setTabIcon(index, tab_icon)

    def _make_header(self, source=None):
        if self.classic:
            if self.brand:
                self.tabs.setCornerWidget(None, Qt.Corner.TopLeftCorner)
                self.brand.deleteLater()
                self.brand = None
            self.tag_source = source or ClassicTagSourceBar(ROOT_USER, reporter=self.reporter)
        else:
            self.tabs.setIconSize(QSize(21, 21))
            self.brand = QWidget()
            trademark = QHBoxLayout(self.brand)
            trademark.setContentsMargins(18, 12, 24, 12)
            trademark.setSpacing(9)
            trademark.addWidget(glyph("brand", size=29))
            self.wordmark = label("RGB Capture", "brand")
            trademark.addWidget(self.wordmark)
            self.brand.setToolTip(f"RGB Capture {APP_VERSION}")
            self.tabs.setCornerWidget(self.brand, Qt.Corner.TopLeftCorner)
            self.tag_source = source or TagSourceBar(ROOT_USER, reporter=self.reporter)
        self._tab_icons()
        self.tabs.setCornerWidget(self.tag_source)
        self.tag_source.changed.connect(self._apply_tag_source)

    def _make_status_bar(self):
        bar = QStatusBar()
        self.setStatusBar(bar)
        if self.classic:
            self._right_status = QLabel("")
            self._right_status.setStyleSheet("color: #f29429; font-weight: 500;")
            bar.addPermanentWidget(self._right_status)
            bar.showMessage("准备就绪")
        else:
            self._left_status = FittingLabel()
            self._left_status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            bar.addPermanentWidget(self._left_status, 1)
            bar.messageChanged.connect(self._left_status.setText)
            self._right_status = FittingLabel()
            self._right_status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            bar.addPermanentWidget(self._right_status, 1)
            bar.setSizeGripEnabled(False)
        if self._windows_mvs_problem:
            from .mvs_setup import add_mvs_button
            add_mvs_button(self, self._windows_mvs_problem)

    def set_appearance(self, name):
        if name not in NAMES or name == self.appearance:
            return False
        reflow = self.classic != (name == "classic")
        if reflow:
            from .layout_switch import blocked, change_layout
            reason = blocked(self)
            if reason:
                self.statusBar().showMessage(reason, 4500)
                return False
        app = QApplication.instance()
        pages = (self.wheat_tab, self.grain_tab)
        old = self.appearance
        self.setUpdatesEnabled(False)
        # 样式重绘会产生数万次同步 Qt 事件。期间不运行嵌套事件循环，暂时摘下
        # 两页的空格过滤器，恢复后再将控制权交还给鼠标或键盘。
        for page in pages:
            app.removeEventFilter(page.auto)
        try:
            self.appearance = name
            install(name)
            if reflow:
                change_layout(self)
            else:
                self._tab_icons()
            self.appearance_menu.refresh()
        except Exception:
            log.exception("无法切换界面外观")
            self.appearance = old
            install(old)
            self.appearance_menu.refresh()
            self.statusBar().showMessage("切换未完成，请稍后再试", 5000)
            return False
        finally:
            for page in pages:
                app.installEventFilter(page.auto)
            self.setUpdatesEnabled(True)
        if self._preferences is not None:
            self._preferences.setValue(PREFERENCE, name)
            self._preferences.sync()
            if self._preferences.status() != self._preferences.Status.NoError:
                self.statusBar().showMessage("已切换，无法保存本机外观偏好", 5000)
        return True

    def _apply_tag_source(self):
        source = self.tag_source
        # This switch controls lookup only for licensed devices. The original
        # personal-key queue still supports the previous explicit offline policy.
        if not source.registration:
            self.reporter.set_offline(source.offline)
        for tab in (self.wheat_tab, self.grain_tab):
            if source.registration:
                tab.set_registration(source.registration.person)
            tab.set_tag_source(source.offline, source.database,
                               source.photographer.currentData(), source.error)

    def _refresh_tag_lock(self):
        busy = any(tab.tag_locked()
                   for tab in (self.wheat_tab, self.grain_tab))
        if self.classic:
            self.tag_source.setEnabled(not busy)
            self.tag_source.setToolTip("请完成或重置当前采集后再切换挂牌库和拍摄人" if busy else "")
        else:
            self.tag_source.set_locked(busy)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "tag_source") and self.brand:
            self.brand.setVisible(self.width() >= 1320)
            self.tag_source.set_compact(self.width() < 1320)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if not self._startup_started:
            self._startup_started = True
            self._auto_connect_active = True
            self._auto_connect_deadline = time.monotonic() + 60.0
            self._auto_connect_timer.start(1000)
            self._auto_deadline_timer.start(60000)
            self.set_right_status("启动后 1 秒自动查找并连接相机")

    def _cancel_auto_connect(self) -> None:
        self._startup_started = True
        self._auto_connect_active = False
        self._auto_stream_target = None
        self._auto_connect_timer.stop()
        self._auto_deadline_timer.stop()
        self._auto_stream_timer.stop()

    def _expire_auto_connect(self) -> None:
        if not self._auto_connect_active:
            return
        self._cancel_auto_connect()
        log.info("启动自动连接已在 60 秒时停止")
        self.set_right_status("自动连接已满 1 分钟，请手动刷新并连接相机")

    def _retry_auto_connect(self, message: str) -> None:
        if not self._auto_connect_active:
            return
        if time.monotonic() >= self._auto_connect_deadline:
            self._expire_auto_connect()
            return
        self.set_right_status(f"{message}；每 5 秒重试，启动满 1 分钟停止")
        self._auto_connect_timer.start(5000)

    def _try_auto_connect(self) -> None:
        self._auto_connect_timer.stop()
        if not self._auto_connect_active:
            return
        if time.monotonic() >= self._auto_connect_deadline:
            self._expire_auto_connect()
            return
        tabs = (self.wheat_tab, self.grain_tab)
        if any(t.camera.is_connected() or t._closing or t._shutting_down for t in tabs):
            self._cancel_auto_connect()
            return
        tab = self.tabs.currentWidget()
        log.info("[%s] 启动自动连接：刷新设备", tab.mode)
        devices = tab.refresh_devices(automatic=True)
        if not self._auto_connect_active:
            return
        # SDK 调用可能较慢，返回后也不能越过重试截止时间继续发起连接。
        if time.monotonic() >= self._auto_connect_deadline:
            self._expire_auto_connect()
            return
        if devices is None or not devices:
            self._retry_auto_connect("刷新失败" if devices is None else "未检测到相机")
            return
        if len(devices) > 1:
            self._multiple_auto_devices(tab)
            return
        try:
            connected = tab.connect_device(automatic=True)
        except CameraError as exc:
            log.warning("启动自动连接失败: %s", exc)
            if (getattr(exc, "device_count", None) or 0) > 1:
                # SDK 最后一次枚举才发现多设备时，同样停止自动连接。
                tab.refresh_devices(automatic=True)
                self._multiple_auto_devices(tab)
            else:
                self._retry_auto_connect(f"自动连接失败: {exc}")
            return
        if not connected:
            self._retry_auto_connect("自动连接未完成")
            return
        self._cancel_auto_connect()
        self._auto_stream_target = tab
        self._auto_stream_timer.start(100)
        log.info("[%s] 启动自动连接成功，100 ms 后进入连续采集", tab.mode)
        self.set_right_status("相机已自动连接，即将进入连续采集")

    def _multiple_auto_devices(self, tab) -> None:
        self._cancel_auto_connect()
        tab.lst_devices.setCurrentRow(-1)
        log.info("检测到多台相机，停止启动自动连接")
        self.set_right_status("检测到多台相机，请手动选择设备并连接")

    def _start_auto_stream(self) -> None:
        tab = self._auto_stream_target
        self._auto_stream_target = None
        self._auto_stream_timer.stop()
        if (tab is None or tab is not self.tabs.currentWidget()
                or tab._closing or tab._shutting_down or not tab.camera.is_connected()):
            return
        tab.start_streaming()

    def _fit_to_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.resize(1280, 800)
            return
        avail = screen.availableGeometry()
        w = min(1600, int(avail.width() * 0.9))
        h = min(900, int(avail.height() * 0.9))
        # 不小于最小尺寸,也不超过屏幕
        w = max(min(w, avail.width()), 1000)
        h = max(min(h, avail.height()), 600)
        self.resize(w, h)
        self.move(
            avail.x() + (avail.width() - w) // 2,
            avail.y() + (avail.height() - h) // 2,
        )

    def set_right_status(self, msg: str) -> None:
        self._right_status.setText(msg)
        if self.classic:
            return
        self._right_status.setMinimumWidth(
            min(int(self.width() * 0.58), self._right_status.fontMetrics().horizontalAdvance(msg) + 22)
        )

    def closeEvent(self, event):  # noqa: N802
        self._cancel_auto_connect()
        # 保存线程先尝试将主图记录写入本地队列，再移除任务。先读任务数，避免漏掉最后一次入队失败。
        pending = self.pipeline.pending_count
        if self.reporter.failed_local:
            event.ignore()
            self._close_timer.stop()
            self.set_right_status('统计队列写入失败；请检查磁盘并重试同步后关闭，照片已保存')
            try:
                self.reporter.retry()
            except Exception:
                # 磁盘仍不可写时保留窗口和内存记录，不能让 Qt 回调异常退出。
                pass
            return
        if pending or self.handoff.active:
            event.ignore()
            self.pipeline.begin_drain()
            for tab in (self.wheat_tab, self.grain_tab):
                tab._closing = True
            self._close_timer.start()
            self._continue_close()
            return
        self._close_timer.stop()
        clean_exit = False
        try:
            wheat = self.wheat_tab.shutdown()
            grain = self.grain_tab.shutdown()
            self.pipeline.shutdown()
            self.reporter.close()
            clean_exit = wheat is not False and grain is not False
        except Exception:
            log.exception("close shutdown error")
        self.updates.stop(clean_exit)
        super().closeEvent(event)

    def _continue_close(self):
        if self.handoff.active:
            self.set_right_status("关闭前等待相机完成取帧…")
        elif not self.pipeline.pending_count:
            self.close()
        else:
            self.set_right_status(
                f"关闭前等待保存 {self.pipeline.pending_count} 张" +
                ("；有保存失败，请在照片栏重试" if self.pipeline.has_failures else "…")
            )
