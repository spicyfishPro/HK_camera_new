"""切页时移交已打开的相机，等待 SDK 归还旧帧期间保持 Qt 事件循环可用。"""
from __future__ import annotations

import logging

from PyQt6.QtCore import QObject, QTimer

log = logging.getLogger(__name__)


class CameraHandoff(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.panels = (window.wheat_tab, window.grain_tab)
        self.source = None
        self.resume = self.stopping = False
        self.poll = QTimer(self)
        self.poll.setInterval(25)
        self.poll.timeout.connect(self._advance)
        window.tabs.currentChanged.connect(self._changed)

    @property
    def active(self):
        return self.source is not None

    def _changed(self, index):
        # 快速往返只保留最后一个目标。没有设备时保留原有的启动自动连接计时器。
        if self.active or index not in (0, 1):
            return
        source, target = self.panels[1 - index], self.panels[index]
        if any(t._closing or t._shutting_down for t in self.panels):
            return
        if not source.camera.is_connected() or target.camera.is_connected() or target._stream:
            return
        self.source = source
        self.resume = source._stream is not None or self.window._auto_stream_target is source
        self.stopping = False
        self.window._cancel_auto_connect()
        for tab in self.panels:
            tab.setEnabled(False)
        self.window.set_right_status("正在切换相机，请稍候…")
        self.poll.start()
        self._advance()

    def _advance(self):
        source = self.source
        if source is None:
            self.poll.stop()
            return
        # 切页已使原来的二维码证据失效。手输的在途取帧仍须等待其离开准备阶段。
        # 已进入后台写盘的任务只持有自己的图像和元数据，不必阻塞切页。
        if source._snap_in_flight:
            return
        if source._stream is not None:
            if not self.stopping:
                self.stopping = True
                source._stream.stop()
            # _on_stream_finished 在 GUI 线程归还原取流线程后才允许重启。
            return
        self.poll.stop()
        target = self.window.tabs.currentWidget()
        try:
            if any(t._closing or t._shutting_down for t in self.panels):
                return
            if target is not source:
                source.move_camera_to(target)
            if not target.camera.is_connected():
                raise RuntimeError("相机已断开")
            if self.resume:
                target.start_streaming()
            page = "麦穗" if target is self.window.wheat_tab else "籽粒"
            self.window.set_right_status(f"相机已切换到{page}采集" + (" · 连续采集" if self.resume else ""))
        except Exception as exc:
            log.exception("相机移交失败")
            self.window.set_right_status(f"相机切换未完成，请检查设备并刷新。{exc}")
        finally:
            self.source = None
            for tab in self.panels:
                tab.setEnabled(True)
                tab._update_button_states()
                tab._refresh_capture_capacity()
