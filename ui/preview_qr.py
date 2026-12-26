"""预览只保留一个正在解码的帧，后来的帧不入队。以下状态仅由 UI 线程推进。"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from PyQt6.QtCore import QObject, pyqtSignal

from core.field_tag_lookup import FieldTagError, detect_field_tag_qr

log = logging.getLogger(__name__)


class PreviewScanner(QObject):
    observed = pyqtSignal(object, str)
    _done = pyqtSignal(int, float, object, str)
    stable_samples = 3
    max_age = 0.95
    min_interval = 0.13
    steady_interval = 0.24

    def __init__(self, parent):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="qr-preview")
        self._done.connect(self._receive)
        self.closed = self.busy = False
        self.epoch = 0
        self._cost = 0.0
        self.reset()

    def reset(self):
        self.epoch += 1
        self._since = time.perf_counter()
        self._sampled = self._last = self._due = 0.0
        self._count = 0
        self.code = None
        self._resolution = 1024
        # 失效的旧工作仍占用唯一槽，直到 _receive 正常归还。

    @property
    def stale(self):
        return bool(self._last and time.perf_counter() - self._last > self.max_age)

    @property
    def stable(self):
        if self._count >= self.stable_samples and not self.stale:
            return self.code
        return None

    def offer(self, frame, stamp):
        now = time.perf_counter()
        if (self.closed or self.busy or stamp < self._since or stamp <= self._sampled
                or now - stamp > self.max_age or now < self._due):
            return False
        self._sampled = stamp
        self.busy = True
        self._pool.submit(self._scan, self.epoch, stamp, frame, self._resolution)
        return True

    def _scan(self, epoch, stamp, frame, side):
        result, problem = None, ""
        try:
            result = detect_field_tag_qr(frame, max_side=side)
        except FieldTagError as exc:
            problem = str(exc)
        except Exception:
            log.exception("preview QR decode failed")
            problem = "无法识别挂牌，请调整角度或光照"
        if not self.closed:
            try:
                self._done.emit(epoch, stamp, result, problem)
            except RuntimeError:
                pass  # 关闭窗口时 Qt 对象可能已释放。

    def _receive(self, epoch, stamp, result, problem):
        self.busy = False
        if self.closed or epoch != self.epoch:
            return
        now = time.perf_counter()
        if now - stamp > self.max_age:
            self.reset()
            self.observed.emit(None, "识别结果已过期，请保持挂牌清晰")
            return
        self._cost = 0.7 * self._cost + 0.3 * (now - stamp)
        code = result.code if result else None
        consecutive = code and self.code == code and stamp - self._last <= self.max_age
        self._count = self._count + 1 if consecutive else int(bool(code))
        self._last, self.code = stamp, code
        # 小码可能在 1024 缩略图上丢失。下一个新帧试更高分辨率，不重扫旧帧。
        if not result:
            self._resolution = 1536 if self._resolution == 1024 else 1024
        base = self.steady_interval if self.stable or not result else self.min_interval
        self._due = stamp + max(base, min(0.55, 4 * self._cost))
        self.observed.emit(result, problem)

    def shutdown(self):
        self.closed = True
        self.reset()
        self._pool.shutdown(wait=False, cancel_futures=True)
