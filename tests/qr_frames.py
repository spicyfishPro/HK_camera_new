"""隔离的预览与快门：测试可以在按下空格和相机返回图像之间更换挂牌。"""
from dataclasses import replace
import time

import cv2
import numpy as np
from PyQt6.QtWidgets import QApplication

from core.acquisition_metadata import FrameSnapshot
from test_acquisition_metadata import sample_frame


def card(*codes, width=840, height=520, mark=0):
    image = np.full((height, width, 3), 240, np.uint8)
    image[0:20, 0:20] = mark
    for i, code in enumerate(codes):
        qr = cv2.QRCodeEncoder_create().encode(code)
        size = min(width // max(len(codes), 1) - 80, height - 100, 300)
        qr = cv2.resize(qr, (size, size), interpolation=cv2.INTER_NEAREST)
        x = (i * 2 + 1) * width // (2 * len(codes)) - size // 2
        y = (height - size) // 2
        image[y:y+size, x:x+size] = cv2.cvtColor(qr, cv2.COLOR_GRAY2BGR)
    return image


class SimulatedStream:
    def __init__(self, tab, frame):
        tab._stream = self
        tab.camera.is_connected = lambda: True
        tab.camera.device = None
        self.frame = frame
        self.shutters = []
        self.before_shutter = None

    @property
    def latest_frame(self):
        return FrameSnapshot(self.frame, replace(sample_frame(), frame_number=len(self.shutters)))

    def fresh_snapshot(self, job_id):
        self.shutters.append(job_id)
        if self.before_shutter:
            self.before_shutter()
        return self.latest_frame

    def set_saving(self, saving):
        pass

    def display_consumed(self):
        pass


def feed(tab, frame, count=3, *, timeout=5):
    """加速模拟新帧到达，后台识别、Qt 回调与快门核验仍走实际实现。"""
    if not tab._stream:
        SimulatedStream(tab, frame)
    tab._stream.frame = frame
    scanner = tab.auto.scanner
    deadline = time.monotonic() + timeout
    for _ in range(count):
        while scanner.busy and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.002)
        scanner._due = 0
        previous = tab.auto._last_frame
        tab._show_preview_frame(frame.copy())
        if (not scanner.busy and previous and tab.auto._last_frame - previous > scanner.max_age
                and previous < tab.auto._last_frame < scanner._since):
            # 切换布局或等网络期间可能停帧。超时后首帧只用于重置识别器，
            # 再送一帧才属于新识别周期。其他未采样情况仍按测试失败处理。
            tab._show_preview_frame(frame.copy())
        if not scanner.busy:
            raise AssertionError(
                f"模拟新帧未被处理 visible={tab.isVisible()} enabled={tab.auto.enabled} "
                f"in_flight={tab._snap_in_flight} frame={tab.auto._last_frame} "
                f"since={scanner._since} sampled={scanner._sampled} due={scanner._due}"
            )
    while scanner.busy and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.002)
    if scanner.busy:
        raise AssertionError("等待预览解码超时")
    QApplication.processEvents()
