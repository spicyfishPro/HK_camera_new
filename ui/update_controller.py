"""状态栏更新入口。联网和验包均在后台执行，安装只接受用户显式确认。"""
from __future__ import annotations

import logging
import sys
import threading

from PyQt6.QtCore import QObject, QSettings, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout,
)

from core.build_info import APP_VERSION
from core.paths import ROOT_USER
from core.update_install import discard_download
from core.update_package import EXE, UpdateError
from core.updates import (
    Cancelled, Download, MacRelease, Release, check_latest, check_mac_latest, download,
)

log = logging.getLogger(__name__)


def _size(value):
    return f"{value / 1_000_000:.2f} MB" if value >= 1_000_000 else f"{max(1, round(value / 1000))} KB"


def _offer(release):
    if release.delta and release.delta.size and release.size:
        # 向下取整，非空补丁不会被显示为节省 100%。
        saved = (release.size - release.delta.size) * 100 // release.size
        saving = f"，节省约 {saved}%" if saved else ""
        return (f"增量更新 {_size(release.delta.size)}{saving}。\n"
                f"增量不可用时将下载完整包（{_size(release.size)}）。")
    if release.size:
        return f"本次需下载完整包（{_size(release.size)}）。"
    return "将优先尝试增量更新，无法使用时下载完整包。"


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
    transfer = pyqtSignal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.macos = sys.platform == "darwin"
        self.available = (sys.platform == "win32" and getattr(sys, "frozen", False)
                          and ROOT_USER.joinpath(EXE).is_file())
        self.settings = window._preferences if window._preferences is not None else QSettings("Wheat", "RGB_Capture")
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
        self.transfer.connect(self._show_transfer)
        self.progress.connect(self._show_progress)
        self.transfer_text = ""
        self._build_dialog()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._auto)
        if self.available or (self.macos and getattr(sys, "frozen", False)):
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
        self.auto.setEnabled(self.available or self.macos)
        self.auto.toggled.connect(lambda enabled: self.settings.setValue("updates/check", enabled))
        layout.addWidget(self.auto)
        privacy = QLabel("保留照片、校正、挂牌库、拍摄进度和设备授权。\n"
                         "确认后才会安装。请先关闭其他采集窗口。")
        privacy.setWordWrap(True)
        if self.macos:
            privacy.setText("下载 macos-arm64 完整包并核对校验值。等照片保存完毕，退出软件后替换应用。"
                            "设备授权和采集记录保留在本机。")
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
        if ((self.available or self.macos) and self.auto.isChecked() and not self.stopped and not self.busy
                and not self.package and not self.box.isVisible()):
            self._start()

    def _start(self, target: Release | None = None):
        if self.busy or self.stopped or (self.macos and target is not None):
            return
        self.busy = True
        cancel = self.cancel = threading.Event()
        self.action.setEnabled(bool(target))
        self.action.setText("取消下载" if target else "正在检查")
        self.close_btn.setText("后台运行")
        self.meter.setVisible(bool(target))
        self.meter.setRange(0, 0)
        self.transfer_text = ""
        self.message.setText("正在核对程序文件并下载更新…" if target else "正在检查 GitHub 正式版…")
        if target:
            self.button.setText("下载中…")

        def work():
            try:
                if self.macos:
                    result = check_mac_latest(APP_VERSION)
                elif target:
                    result = download(target, ROOT_USER, cancel, self.progress.emit, status=self.transfer.emit)
                else:
                    result = check_latest(APP_VERSION)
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

    def _show_transfer(self, text):
        if self.stopped or self.cancel.is_set():
            return
        self.transfer_text = text
        self.meter.setRange(0, 0)
        self.message.setText(f"{text}…")

    def _show_progress(self, count, total):
        if self.stopped or self.cancel.is_set():
            return
        self.meter.setRange(0, total)
        self.meter.setValue(count)
        if count == total:
            self.message.setText("正在验证增量还原结果…" if self.transfer_text == "增量更新"
                                 else "正在校验完整包…")
        else:
            received = _size(count) + (f" / {_size(total)}" if total else "")
            self.message.setText(f"{self.transfer_text}　{received}")

    def _finished(self, result):
        if self.stopped:
            if isinstance(result, Download):
                discard_download(result.stage)
            return
        self.busy = False
        self.action.setEnabled(True)
        self.close_btn.setText("关闭")
        self.meter.hide()
        if self.macos:
            self.release = None
        if isinstance(result, MacRelease):
            self.release = result
            self.button.setText(f"有新版 {result.version}")
            self.action.setText("打开 Mac 下载页")
            self.message.setText(f"发现适用于 Apple 芯片的正式版 {result.version}。")
            return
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
            self.message.setText(f"发现正式版 {self.release.version}。\n" +
                                 (_offer(self.release) if self.available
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
        kind = "增量更新" if self.package.source else "完整包"
        amount = f"（{_size(self.package.size)}）" if self.package.size else ""
        self.message.setText(f"版本 {self.package.version} {kind}{amount}已通过签名验证。\n"
                             "安装时会停止预览，更新完成后自动重启软件。")
        self.action.setText("安装并重启")

    def _clicked(self):
        if self.busy:
            self.cancel.set()
            self.action.setEnabled(False)
            self.message.setText("正在取消…")
        elif self.macos and isinstance(self.release, MacRelease):
            if not QDesktopServices.openUrl(QUrl(self.release.page)):
                self.message.setText(f"请在浏览器中打开 {self.release.page}")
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
