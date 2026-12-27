"""状态栏更新入口。联网和验包均在后台执行，安装只接受用户显式确认。"""
from __future__ import annotations

import logging
import sys
import threading

from PyQt6.QtCore import QObject, QSettings, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout,
)

from core.build_info import APP_VERSION
from core.paths import ROOT_USER
from core.update_install import discard_download
from core.update_package import EXE, UpdateError
from core.updates import Cancelled, Download, Release, check_latest, download

log = logging.getLogger(__name__)


def install_blocked(window) -> str:
    if window.reporter.failed_local:
        return "本地统计队列写入失败，请检查磁盘并重试同步"
    if window.pipeline.has_failures:
        return "有保存失败的照片，请先在照片栏重试"
    if window.handoff.active:
        return "相机正在切页，请等切换完成"
    if window.pipeline.pending_count or any(
            t._pending() or t._snap_in_flight for t in (window.wheat_tab, window.grain_tab)):
        return "正在取帧或保存，请等照片写入完成"
    for tab, page in ((window.wheat_tab, "麦穗"), (window.grain_tab, "籽粒")):
        if tab._closing or tab._shutting_down:
            return "软件正在退出"
        if tab.tag_locked():
            return f"{page}页面还有进行中的采集，请先完成或重置该页"
    return ""


class UpdateController(QObject):
    completed = pyqtSignal(object)
    progress = pyqtSignal(int, int)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.available = (sys.platform == "win32" and getattr(sys, "frozen", False)
                          and ROOT_USER.joinpath(EXE).is_file())
        self.settings = QSettings("Wheat", "RGB_Capture")
        self.button = QPushButton("检查更新")
        self.button.setProperty("role", "link")
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.setToolTip(f"当前版本 {APP_VERSION}\n从 GitHub 获取正式版")
        self.button.clicked.connect(self.show)
        window.statusBar().addPermanentWidget(self.button)
        self.busy = self.stopped = False
        self.cancel = threading.Event()
        self.release = self.package = self.install = None
        self.completed.connect(self._finished)
        self.progress.connect(self._show_progress)
        self._build_dialog()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._auto)
        if self.available:
            self.timer.start(12 * 60 * 60 * 1000)
            QTimer.singleShot(8000, self._auto)

    def _build_dialog(self):
        box = self.box = QDialog(self.window)
        box.setWindowTitle("RGB Capture 软件更新")
        box.setMinimumWidth(440)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        heading = QLabel(f"RGB Capture  当前版本 {APP_VERSION}")
        heading.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(heading)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        self.meter = QProgressBar()
        self.meter.hide()
        layout.addWidget(self.meter)
        self.auto = QCheckBox("启动后及每 12 小时自动检查 GitHub 正式版")
        self.auto.setChecked(self.settings.value("updates/check", True, type=bool))
        self.auto.setEnabled(self.available)
        self.auto.toggled.connect(lambda enabled: self.settings.setValue("updates/check", enabled))
        layout.addWidget(self.auto)
        privacy = QLabel("只更新程序文件，保留照片、校正、挂牌库、拍摄进度和设备授权。\n"
                         "后台检查不会自动安装。安装前请关闭其他采集窗口。")
        privacy.setWordWrap(True)
        layout.addWidget(privacy)
        row = QHBoxLayout()
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(box.reject)
        self.action = QPushButton()
        self.action.setProperty("role", "primary")
        self.action.clicked.connect(self._clicked)
        row.addStretch()
        for button in (self.close_btn, self.action):
            button.setDefault(False)
            button.setAutoDefault(False)
            row.addWidget(button)
        layout.addLayout(row)

    def show(self):
        if self.stopped:
            return
        if not self.busy and self.package is None and self.release is None:
            self._start()
        elif self.package:
            self._ready()
        self.box.open()

    def _auto(self):
        if (self.available and self.auto.isChecked() and not self.stopped and not self.busy
                and not self.package and not self.box.isVisible()):
            self._start()

    def _start(self, target: Release | None = None):
        if self.busy or self.stopped:
            return
        self.busy = True
        cancel = self.cancel = threading.Event()
        self.action.setEnabled(bool(target))
        self.action.setText("取消下载" if target else "正在检查")
        self.close_btn.setText("后台运行")
        self.meter.setVisible(bool(target))
        self.meter.setRange(0, 0)
        self.message.setText("正在核对程序文件并下载更新…" if target else "正在检查 GitHub 正式版…")
        if target:
            self.button.setText("下载中…")

        def work():
            try:
                result = (download(target, ROOT_USER, cancel, self.progress.emit)
                          if target else check_latest(APP_VERSION))
            except Exception as exc:
                result = exc
            if cancel.is_set() and isinstance(result, Download):
                discard_download(result.stage)
                result = Cancelled("已取消下载")
            try:
                self.completed.emit(result)
            except RuntimeError:  # 正常退出后不再访问 Qt 对象。
                if isinstance(result, Download):
                    discard_download(result.stage)

        threading.Thread(target=work, name="release-check", daemon=True).start()

    def _show_progress(self, count, total):
        if self.stopped:
            return
        self.meter.setRange(0, total)
        self.meter.setValue(count)
        self.message.setText("正在校验更新包…" if count == total else
                             f"正在下载，已收到 {count / (1024**2):.1f} MB")

    def _finished(self, result):
        if self.stopped:
            if isinstance(result, Download):
                discard_download(result.stage)
            return
        self.busy = False
        self.action.setEnabled(True)
        self.close_btn.setText("关闭")
        self.meter.hide()
        if isinstance(result, Download):
            self.package = result
            self._ready()
            return
        if isinstance(result, Release):
            self.release = result
        elif result is None:
            self.release = None
        if self.release:
            self.button.setText(f"有新版 {self.release.version}")
            self.action.setText("下载更新")
            self.action.setEnabled(bool(self.available))
            self.message.setText(f"发现正式版 {self.release.version}。" +
                                 ("下载并验证后可选择安装时间。" if self.available
                                  else "请在 Windows 正式版中安装更新。"))
        else:
            self.button.setText("检查更新")
            self.action.setText("再次检查")
            self.message.setText("当前已是最新正式版。")
        if isinstance(result, Exception):
            if isinstance(result, UpdateError):
                error = str(result)
            elif isinstance(result, (PermissionError, FileNotFoundError)):
                error = "请确认已完整解压到可写文件夹，且程序文件齐全"
            else:
                error = "无法完成更新，请检查 GitHub 网络连接和磁盘空间后重试。可继续离线拍照。"
            self.message.setText(error)
            if self.release:
                self.action.setText("重新下载")
            # 记录错误类别，避免将临时下载链接和查询参数写入日志。
            log.info("更新操作未完成 (%s)", type(result).__name__)

    def _ready(self):
        self.button.setText(f"安装 {self.package.version}")
        self.message.setText(f"版本 {self.package.version} 已下载并通过签名验证。\n"
                             "选择安装后会停止预览、退出程序，完成更新后自动重新打开。")
        self.action.setText("安装并重启")

    def _clicked(self):
        if self.busy:
            self.cancel.set()
            self.action.setEnabled(False)
            self.message.setText("正在取消…")
        elif self.package is None:
            self._start(self.release)
        else:
            reason = install_blocked(self.window)
            if reason:
                self.message.setText(reason + "。完成后再点安装并重启。")
                return
            self.install = self.package
            self.box.accept()
            if not self.window.close():
                self.install = None

    def stop(self, clean_exit: bool):
        self.stopped = True
        self.timer.stop()
        self.cancel.set()
        self.box.reject()
        if not clean_exit:
            self.install = None
        if self.package is not None and self.install is None:
            discard_download(self.package.stage)
