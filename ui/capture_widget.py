"""图像采集 widget。麦穗(wheat)/籽粒(grain)共用,只在 side 控件上区分。"""
from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
import logging
import sqlite3
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from typing import Literal, Optional

import cv2
import numpy as np
from PyQt6.QtCore import Qt, QTimer, QRectF, QPointF, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QImage, QPixmap, QShortcut, QKeySequence, QPainter, QColor, QPen,
    QPolygonF, QBrush,
)
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QGridLayout, QGroupBox, QPushButton,
    QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QLabel, QCheckBox,
    QListWidget, QListWidgetItem, QTabWidget, QFileDialog, QMessageBox,
    QSizePolicy, QApplication, QAbstractSpinBox, QButtonGroup,
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QGraphicsPolygonItem,
    QFrame, QScrollArea, QSplitter, QStackedWidget,
)

from core import naming, wb_config
from core.capture_storage import prepare_row_storage, StorageError
from core.custom_material import CustomMaterial
from core.acquisition_metadata import (
    CaptureMetadata,
    FrameSnapshot,
)
from core.camera import HikCamera, CameraError, DeviceInfo
from core.capture_pipeline import CapturePipeline, CaptureJob, CaptureEvent
from core.correction import FlatFieldCorrection
from core.field_tag_lookup import (
    FieldTagError,
    build_field_tag_api_url,
    normalize_field_tag_code,
    parse_field_tag_response,
)
from core.offline_tags import OfflineTagDatabase
from core.device_auth import DeviceError, TRANSIENT_TAG_HTTP
from core.field_tag_lookup import parse_field_tag_data
from core.paths import CALIB_DIR as _CALIB_DIR, LOGS_DIR as _LOG_DIR, CAPTURE_LOG as _CAPTURE_LOG
from core.quality import BRISQUEScorer, DEFAULT_THRESHOLD
from .auto_capture import AutoCapture
from .photo_actions import reset_gallery
from . import repetitions
from .classic import layout as classic_view
from .capture_status import CaptureStatus, position
from .controls import (
    ChoiceBox, DecimalBox, FittingLabel, InfoButton, IntegerBox, WrappingLabel,
    button, glyph, label, rule, set_symbol,
)
from .style import themed
from .style import (
    ACCENT, DANGER, ERROR, INK, KEY_EDGE, MUTED, ON_PRIMARY, PHOTO_MARK, SUCCESS, canvas, color as resolve,
)
from .spike_panel import SpikePanel, WHEAT_SIDES, GRAIN_SIDES
from .stream_worker import StreamWorker
from .photo_gallery import PhotoGallery

_BRISQUE_HISTORY_LEN = 10

log = logging.getLogger(__name__)

Mode = Literal["wheat", "grain"]
PrefixSource = Literal["manual", "qr", "custom"]


class _MiniMap(QWidget):
    """左上角全景缩略图(放大后显示)。画缩略图 + 当前可视区框。
    只读不交互,鼠标事件穿透给底下的画面。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thumb: Optional[QPixmap] = None
        self._view_rect: Optional[QRectF] = None  # thumb 坐标系
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def update_content(self, thumb: QPixmap, view_rect: QRectF) -> None:
        self._thumb = thumb
        self._view_rect = view_rect
        if self.size() != thumb.size():
            self.setFixedSize(thumb.size())
        self.update()

    def paintEvent(self, event):  # noqa: N802
        if self._thumb is None:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, self._thumb)
        # 外边框
        p.setPen(QPen(QColor(resolve(ON_PRIMARY)), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)
        # 可视区框
        if self._view_rect is not None:
            # 两道等比描边让缩略图上的取景框在黑底和浅色样本上都能辨认。
            p.setPen(QPen(QColor(resolve(ON_PRIMARY)), 4))
            p.drawRect(self._view_rect)
            p.setPen(QPen(QColor(resolve(PHOTO_MARK)), 2))
            fill = QColor(resolve(PHOTO_MARK))
            fill.setAlpha(32)
            p.setBrush(fill)
            p.drawRect(self._view_rect)


class ImageView(QGraphicsView):
    """图像显示区,基于 QGraphicsView。

    交互(类似海康 MVS):
      - 滚轮:以鼠标为锚点缩放(0.05× ~ 50×)
      - 左键拖动:平移
      - 双击:在「适应窗口」与「100% 实际像素」之间切换
      - 工具栏:显示当前缩放百分比
      - 左上角:放大后显示全景缩略图 + 可视区框

    保存路径不受显示缩放影响 — snap 走 stream.latest_frame 全分辨率快照。
    """

    _MIN_ZOOM = 0.02
    _MAX_ZOOM = 50.0
    _ZOOM_STEP = 1.2
    display_cleared = pyqtSignal()
    zoom_changed = pyqtSignal(str)
    device_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # Scene + pixmap item
        self._scene = QGraphicsScene(self)
        self._pixmap_item = QGraphicsPixmapItem()
        self._pixmap_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._scene.addItem(self._pixmap_item)
        self._qr_outline_item = QGraphicsPolygonItem()
        pen = QPen(QColor(resolve(PHOTO_MARK)), 3)
        pen.setCosmetic(True)
        self._qr_outline_item.setPen(pen)
        self._qr_outline_item.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        self._qr_outline_item.setZValue(10)
        self._qr_outline_item.hide()
        self._scene.addItem(self._qr_outline_item)
        self._qr_outline_timer = QTimer(self)
        self._qr_outline_timer.setSingleShot(True)
        self._qr_outline_timer.timeout.connect(self.clear_qr_outline)
        self.setScene(self._scene)

        # 渲染 + 锚点 + 拖动
        self.setRenderHints(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        canvas(self)
        self.setFrameShape(QFrame.Shape.NoFrame)

        # 侧边照片栏展开时允许实时画面随剩余空间缩小，避免小屏裁切。
        self.setMinimumSize(240, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        self._has_first_frame: bool = False
        self._last_pix_size = None  # 记录尺寸,变化时重置 scene rect

        self._auto_fit = True
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_if_needed)
        self._empty = QWidget(self.viewport())
        empty = QVBoxLayout(self._empty)
        empty.setSpacing(10)
        center = Qt.AlignmentFlag.AlignCenter
        empty.addWidget(glyph("camera", MUTED, 52), 0, center)
        self._empty_title = label("等待相机连接", "section")
        self._empty_hint = label("接入相机后，在设备页刷新并连接。")
        self._empty_hint.setWordWrap(True)
        self._empty_hint.setAlignment(center)
        self._empty_button = button("设备管理", symbol="settings", role="secondary")
        self._empty_button.clicked.connect(self.device_requested)
        empty.addWidget(self._empty_title, 0, center)
        empty.addWidget(self._empty_hint)
        empty.addSpacing(5)
        empty.addWidget(self._empty_button, 0, center)

        # 左上角全景缩略图(放大后才显示)
        self._minimap = _MiniMap(self.viewport())
        self._minimap.hide()
        self._MINIMAP_MAX = 180   # 缩略图长边像素

        # Overlay 警告 label(顶部居中)
        self._retry_warning = False
        self._overlay = QLabel(self.viewport())
        self._overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overlay.setTextFormat(Qt.TextFormat.PlainText)
        self._overlay.setWordWrap(True)
        themed(self._overlay,
            f"background-color: {DANGER}; color: white;"
            "font-size: 20px; font-weight: 600; padding: 12px 18px; border-radius: 8px;"
        )
        self._overlay.hide()
        self._overlay_timer = QTimer(self)
        self._overlay_timer.setSingleShot(True)
        self._overlay_timer.timeout.connect(self._overlay.hide)

    # ---------------- 公共 API(与旧 ImageView 兼容) ----------------

    def set_bgr(self, bgr: np.ndarray) -> None:
        if bgr is None or bgr.size == 0:
            return
        h, w = bgr.shape[:2]
        if bgr.ndim == 2:
            qimg = QImage(bgr.data, w, h, w, QImage.Format.Format_Grayscale8)
        else:
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            rgb_contig = np.ascontiguousarray(rgb)
            qimg = QImage(rgb_contig.data, w, h, 3 * w, QImage.Format.Format_RGB888)
        # copy() 因为 numpy buffer 出函数就失效
        pixmap = QPixmap.fromImage(qimg.copy())
        self._pixmap_item.setPixmap(pixmap)

        # 尺寸变了或第一帧 → 更新 scene rect,首帧自动适配窗口
        if self._last_pix_size != pixmap.size():
            self._scene.setSceneRect(self._pixmap_item.boundingRect())
            self._last_pix_size = pixmap.size()
            self._empty.hide()
            self._has_first_frame = True
            self._fit_if_needed()
        # 放大状态下刷新缩略图内容(跟着实时画面更新)
        if self._minimap.isVisible():
            self._update_minimap()

    def clear_display(self) -> None:
        self.clear_qr_outline()
        self._pixmap_item.setPixmap(QPixmap())
        self._has_first_frame = False
        self._last_pix_size = None
        self._auto_fit = True
        self.zoom_changed.emit("—")
        self._empty.show()
        self._position_empty()
        self._minimap.hide()
        self.display_cleared.emit()

    def show_qr_outline(
        self, points: np.ndarray, duration_ms: int = 5000
    ) -> None:
        """按图像坐标显示二维码四边形，并在指定时间后清除。"""
        array = np.asarray(points, dtype=float).reshape(-1, 2)
        if array.shape != (4, 2) or not np.isfinite(array).all():
            return
        polygon = QPolygonF([QPointF(float(x), float(y)) for x, y in array])
        self._qr_outline_item.setPolygon(polygon)
        self._qr_outline_item.show()
        self._qr_outline_timer.start(duration_ms)

    def clear_qr_outline(self) -> None:
        self._qr_outline_timer.stop()
        self._qr_outline_item.hide()
        self._qr_outline_item.setPolygon(QPolygonF())

    def clear_retry_warning(self) -> None:
        """已重新抓拍时撤掉上次失败提示，保留元数据等其他警告。"""
        if self._retry_warning:
            self._overlay_timer.stop()
            self._overlay.hide()
            self._retry_warning = False

    def show_warning(self, text: str, duration_ms: int = 3000, *, retry=False) -> None:
        """画面顶部居中叠加红底白字警告,持续 duration_ms 毫秒。"""
        self._retry_warning = retry
        self._overlay.setText(text)
        self._overlay.adjustSize()
        self._overlay.raise_()
        self._overlay.show()
        self._position_overlay()
        QTimer.singleShot(0, self._position_overlay)
        self._overlay_timer.start(duration_ms)

    # ---------------- 缩放控制 ----------------

    def _fit_if_needed(self):
        if self._auto_fit and self._has_first_frame:
            self.fit_to_window()

    def fit_to_window(self) -> None:
        self._auto_fit = True
        if self._pixmap_item.pixmap().isNull():
            return
        self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)
        self._update_zoom_label()
        self._update_minimap()

    def zoom_actual(self) -> None:
        """1:1 实际像素。"""
        if not self._has_first_frame:
            return
        self._auto_fit = False
        self.resetTransform()
        self._update_zoom_label()
        self._update_minimap()

    def wheelEvent(self, event):  # noqa: N802
        if self._pixmap_item.pixmap().isNull():
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = self._ZOOM_STEP if delta > 0 else (1.0 / self._ZOOM_STEP)
        cur = self.transform().m11()
        new = cur * factor
        if new < self._MIN_ZOOM or new > self._MAX_ZOOM:
            return
        self._auto_fit = False
        self.scale(factor, factor)
        self._update_zoom_label()
        self._update_minimap()
        event.accept()

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        if self._pixmap_item.pixmap().isNull():
            return super().mouseDoubleClickEvent(event)
        cur = self.transform().m11()
        # 接近 100% 则切到 fit,否则切到 100%
        if abs(cur - 1.0) < 0.01:
            self.fit_to_window()
        else:
            self.zoom_actual()

    # ---------------- 内部:位置/标签 ----------------

    def _update_zoom_label(self) -> None:
        pct = int(round(self.transform().m11() * 100))
        self.zoom_changed.emit(f"{pct}%")

    def set_camera_ready(self, connected: bool, streaming: bool):
        title = "等待相机连接"
        hint = "接入相机后，在设备页刷新并连接。"
        if connected:
            title = "等待画面" if streaming else "相机已连接"
            hint = "正在获取第一帧画面。" if streaming else "点击上方的连续采集，开始实时预览。"
        self._empty_title.setText(title)
        self._empty_hint.setText(hint)
        self._position_empty()

    def _position_empty(self):
        width = min(380, self.viewport().width())
        height = min(self._empty.sizeHint().height(), self.viewport().height())
        self._empty.setGeometry((self.viewport().width() - width) // 2,
                                (self.viewport().height() - height) // 2, width, height)

    def _position_overlay(self) -> None:
        if self._overlay.isHidden():
            return
        available = max(1, self.viewport().width() - 12)
        self._overlay.setMaximumWidth(available)
        # 短提示按自然宽度排版，避免 QLabel 自动换行拆散“质量不合格”。
        longest = max((self._overlay.fontMetrics().horizontalAdvance(line)
                       for line in self._overlay.text().splitlines()), default=0)
        self._overlay.setWordWrap(longest + 40 > available)
        self._overlay.adjustSize()
        x = max(0, (self.viewport().width() - self._overlay.width()) // 2)
        self._overlay.move(x, 20)

    def _update_minimap(self) -> None:
        """放大(整图装不下)时,左上角显示全景缩略图 + 可视区框;否则隐藏。"""
        pm = self._pixmap_item.pixmap()
        if pm.isNull():
            self._minimap.hide()
            return
        scene_rect = self._scene.sceneRect()
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        # 整图都看得见(没放大)→ 不需要缩略图
        if (visible.width() >= scene_rect.width() - 1
                and visible.height() >= scene_rect.height() - 1):
            self._minimap.hide()
            return
        # 缩略图
        long_side = max(pm.width(), pm.height())
        scale = self._MINIMAP_MAX / long_side if long_side > 0 else 1.0
        tw = max(1, int(pm.width() * scale))
        th = max(1, int(pm.height() * scale))
        thumb = pm.scaled(
            tw, th, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        # 可视区(裁到图内)→ 缩略图坐标
        vis = visible.intersected(scene_rect)
        vx = (vis.x() - scene_rect.x()) * scale
        vy = (vis.y() - scene_rect.y()) * scale
        vw = vis.width() * scale
        vh = vis.height() * scale
        self._minimap.update_content(thumb, QRectF(vx, vy, vw, vh))
        self._minimap.move(10, 10)
        self._minimap.show()
        self._minimap.raise_()

    def scrollContentsBy(self, dx, dy):  # noqa: N802
        super().scrollContentsBy(dx, dy)
        self._update_minimap()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._position_overlay()
        self._position_empty()
        if self._auto_fit:
            self._fit_timer.start(0)
        self._update_minimap()


class CaptureWidget(QWidget):
    """采集 tab。mode='wheat' 显示 side 控件,'grain' 隐藏。"""

    # 抓拍后台线程 → 主线程的通讯信号(Qt 自动 QueuedConnection)
    # 挂牌二维码后台线程 → 主线程
    _qr_detection_failed = pyqtSignal(int, str)        # request_id, safe_message
    # 两个页签之间仅在内存中同步，不接入任何持久化配置。
    bearer_key_changed = pyqtSignal(str)
    tag_lock_changed = pyqtSignal()
    _device_tag_done = pyqtSignal(int, object)
    _tag_transport_failed = pyqtSignal(int, str, bool)
    # 手动设备操作接管后，取消主窗口尚未执行的启动自动流程。
    device_control_requested = pyqtSignal()

    _pipeline_event = pyqtSignal(object)

    def __init__(self, mode: Mode, parent=None, pipeline=None, reporter=None, *, classic=False, preferences=None):
        super().__init__(parent)
        self.mode: Mode = mode
        self.classic = classic
        self._capture_preferences = preferences
        stored_target = repetitions.stored_reps(mode, preferences)
        self.reps = stored_target or repetitions.DEFAULTS[mode]
        self._tag_reps = self.reps
        self._custom_reps = repetitions.preferred_reps(mode, preferences, custom=True)
        self._sync_rep_target = stored_target is not None
        self.reporter = reporter
        self._device = getattr(reporter, 'device', None)
        self._person = None
        self._save_root: Optional[Path] = None
        self._picked_directory = False
        self._report_context = None
        self._qr_info = None
        self._custom_info: CustomMaterial | None = None
        self._offline = False
        self._tag_db: OfflineTagDatabase | None = None
        self._offline_photographer_id: int | None = None
        self._tag_db_error = ""
        self._deferred_bearer_key = None
        self._last_context_options = None
        self.camera = HikCamera()
        self._stream: Optional[StreamWorker] = None
        self._save_dir: Optional[Path] = None
        self._devices: list[DeviceInfo] = []
        self._connected_info: DeviceInfo | None = None
        self._rotation_deg: int = 180
        self._owner = uuid4().hex
        self._owns_pipeline = pipeline is None
        self.pipeline = pipeline or CapturePipeline(self._pipeline_event.emit,
                                                   primary_saved=reporter.record if reporter else None)
        self._pipeline_event.connect(self._on_pipeline_event)
        self._capture_attempts = {}
        self._outstanding = set()
        # 取消 Future 无法中断已发出的 HTTPS。首轮和补查同时卡住时，换牌或退避重试仍能发出。
        self._lookup_pool = ThreadPoolExecutor(3, thread_name_prefix="capture-tag")
        self._lookup_futures = []
        self._tag_retry = None
        self._tag_transport_errors = 0
        self._tag_retry_timer = QTimer(self)
        self._tag_retry_timer.setSingleShot(True)
        self._tag_retry_timer.timeout.connect(self._retry_current_tag)
        self._setting_format = False
        self._preferred_format = "PNG"
        self._preparing_id = None
        self._closing = False
        self._capacity_timer = QTimer(self)
        self._capacity_timer.setInterval(100)
        self._capacity_timer.timeout.connect(self._refresh_capture_capacity)
        self._capacity_timer.start()
        self._latest_preview_bgr: Optional[np.ndarray] = None
        self._prefix_source: PrefixSource = "manual"
        self._active_field_tag_code: Optional[str] = None
        self._row_storage = None
        self._qr_request_code: Optional[str] = None
        self._qr_request_id: int = 0
        self._qr_request_pending: bool = False
        self._qr_reply: Optional[QNetworkReply] = None
        self._shutting_down: bool = False
        self._network_manager = QNetworkAccessManager(self)
        self._qr_timeout_request_id: Optional[int] = None
        self._qr_timeout_timer = QTimer(self)
        self._qr_timeout_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._qr_timeout_timer.setSingleShot(True)
        self._qr_timeout_timer.timeout.connect(self._on_field_tag_request_timeout)
        # 防止参数回填触发 setter
        self._loading_params: bool = False
        # 元数据热路径不再每张通过 SDK 回读。连接/刷新/成功设置时
        # 更新这些值，抓拍时只快照内存字典。
        self._metadata_float_cache: dict[str, float | None] = {
            "ExposureTime": None,
            "Gain": None,
        }
        self._metadata_enum_cache: dict[str, int | None] = {
            "ExposureAuto": None,
            "GainAuto": None,
            "TriggerMode": None,
        }
        # 抓拍并发护栏 —— 防 spacebar / 按钮叠加触发
        self._snap_in_flight: bool = False
        # 平场校正(FFC) — 每个 tab 一份(麦穗/籽粒可能光照不同)
        self.correction = FlatFieldCorrection()
        # BRISQUE 评分器(初始化便宜,但 compute 不线程安全,只在工作线程独占使用)
        try:
            self.brisque = BRISQUEScorer()
            self._brisque_ok = True
        except Exception:
            log.exception("BRISQUE 初始化失败,质量评分功能将禁用")
            self.brisque = None
            self._brisque_ok = False
        self._brisque_threshold: float = DEFAULT_THRESHOLD
        self._brisque_history: deque[float] = deque(maxlen=_BRISQUE_HISTORY_LEN)

        # 两页共用采集工作流，籽粒无正侧面。
        self.spike_panel: Optional[SpikePanel] = None

        self._build_ui(self)
        self.auto = AutoCapture(self)
        self._bind_signals()
        # 空格由 AutoCapture 的按键过滤器处理，长按与弹窗不能重复触发。
        # Esc 释放任何输入控件的焦点(让 editingFinished 触发)
        sc_esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        sc_esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc_esc.activated.connect(self._clear_input_focus)

        self._device_tag_done.connect(self._start_resolved_tag)
        self._tag_transport_failed.connect(self._on_tag_transport_failed)
        self._qr_detection_failed.connect(self._on_qr_detection_failed)
        self.view.display_cleared.connect(self._on_preview_cleared)
        # 启动时尝试加载持久化的白场参考
        self._try_load_persisted_ffc()
        self._update_button_states()
        self._refresh_ffc_status()
        self._refresh_wb_preset_label()
        self._update_prefix_source_controls()
        if not self.classic:
            self._update_manual_hint(self.spike_panel.workflow, True)
        self._sync_status_timer = QTimer(self)
        self._sync_status_timer.setInterval(1000)
        self._sync_status_timer.timeout.connect(self._refresh_sync_status)
        self._sync_status_timer.start()

    # ============================== UI ==============================

    def _build_ui(self, host) -> None:
        if self.classic:
            return classic_view.build(self, host)
        outer = QHBoxLayout(host)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._capture_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._capture_splitter.setChildrenCollapsible(False)
        self._capture_splitter.setHandleWidth(2)
        self._gallery_resized = False
        self._capture_splitter.splitterMoved.connect(self._remember_gallery_width)
        self.gallery = PhotoGallery(self.pipeline, host)
        self.gallery.mode = self.mode
        self.gallery.retry_requested.connect(self.pipeline.retry)
        # 折叠时让照片栏按钮靠上，余下高度交给容器，避免限制整个分割器。
        gallery_host = QWidget()
        holder = QVBoxLayout(gallery_host)
        holder.setContentsMargins(0, 0, 0, 0)
        holder.setSpacing(0)
        holder.addWidget(self.gallery, 1)
        holder.addStretch(0)
        self._capture_splitter.addWidget(gallery_host)
        self._capture_splitter.addWidget(self._build_stage())
        self._capture_splitter.setStretchFactor(0, 0)
        self._capture_splitter.setStretchFactor(1, 1)
        outer.addWidget(self._capture_splitter, 1)

        if self.mode == "wheat":
            panel = SpikePanel(title="麦穗工作流", sides=WHEAT_SIDES, default_reps=self.reps)
        else:
            panel = SpikePanel(title="籽粒工作流", sides=GRAIN_SIDES, default_reps=self.reps)
        self.spike_panel = panel
        panel.set_prefix_clearer(self._clear_prefix_after_workflow)
        panel.set_disk_checker(self._spike_file_exists)
        panel.set_precheck(self._spike_precheck)
        panel.start_requested.connect(self._on_workflow_start_requested)
        panel.workflow_state_changed.connect(self._on_workflow_state_changed)
        panel.workflow_completed.connect(self._on_workflow_completed)

        self.rail = QWidget()
        self.rail.setObjectName("rail")
        right = QVBoxLayout(self.rail)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self._pages = QStackedWidget()
        self._pages.setObjectName("pages")
        self.task_scroll = self._wrap_scroll(self._build_task())
        self._pages.addWidget(self.task_scroll)
        self.param_tabs = self._build_param_tabs()
        self._pages.addWidget(self.param_tabs)
        right.addWidget(self._pages, 1)
        self.shutter_area = self._build_shutter()
        right.addLayout(self.shutter_area)
        outer.addWidget(self.rail)
        self.settings_button.toggled.connect(self._show_settings)
        self.view.device_requested.connect(self._show_devices)

        self.le_prefix.textChanged.connect(panel.request_refresh)
        self.cb_format.currentIndexChanged.connect(panel.request_refresh)
        self.le_prefix.editingFinished.connect(self._sync_gallery_context)
        self.cb_format.currentTextChanged.connect(self._format_changed)

    def _remember_gallery_width(self, *_):
        self._gallery_resized = True

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if not self.classic:
            self._size_rail(event.size())

    def _size_rail(self, size):
        width = size.width()
        rail = max(340, min(420, round(width * .252)))
        self.rail.setFixedWidth(rail)
        height = size.height()
        self.shutter_area.setContentsMargins(18, 36 if height < 520 else 10, 18, 18)
        layout = self.task_scroll.widget().layout()
        layout.setSpacing(5 if height < 620 else 7 if height < 730 else 13)
        layout.setContentsMargins(17 if height < 730 else 19, 8 if height < 730 else 14, 18, 6)
        if not self._gallery_resized and not self.gallery.list.isHidden():
            gallery = max(204, min(318, round(width * .174)))
            self._capture_splitter.setSizes([gallery, max(1, width - rail - gallery - 2)])

    def _build_stage(self) -> QWidget:
        stage = QWidget()
        stage.setObjectName("stage")
        inner = QVBoxLayout(stage)
        inner.setContentsMargins(14, 9, 14, 14)
        inner.setSpacing(8)
        self.view = ImageView()
        self.view.setAccessibleName("拍摄预览")
        self.view.setAccessibleDescription("用滚轮缩放，拖动平移，双击切换完整画面和实际像素。")
        bar = QHBoxLayout()
        bar.setSpacing(5)
        self.live_mark = glyph("live", MUTED, 17)
        self.live_status = FittingLabel("未连接相机", "file")
        self.live_status.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        bar.addWidget(self.live_mark)
        bar.addWidget(self.live_status)
        bar.addStretch(1)
        self.btn_stream = button("连续采集")
        self.btn_single = button("单次采集", role="secondary", tip="获取一帧画面用于预览，不保存照片")
        self.zoom_percent = label("—", "file")
        self.zoom_percent.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom_percent.setMinimumWidth(43)
        self.view.zoom_changed.connect(self.zoom_percent.setText)
        self.fit_button = button("", symbol="fit", role="tool", tip="适应窗口，显示完整画面")
        self.actual_button = button("1:1", role="tool", tip="实际像素，双击画面也可切换")
        self.fit_button.clicked.connect(self.view.fit_to_window)
        self.actual_button.clicked.connect(self.view.zoom_actual)
        self.settings_button = button("相机设置", symbol="settings", tip="相机参数、图像处理与设备连接")
        self.settings_button.setCheckable(True)
        bar.addWidget(self.btn_stream)
        bar.addSpacing(9)
        bar.addWidget(self.zoom_percent)
        bar.addWidget(self.fit_button)
        bar.addWidget(self.actual_button)
        bar.addSpacing(8)
        bar.addWidget(self.settings_button)
        inner.addLayout(bar)
        inner.addWidget(self.view, 1)
        return stage

    def _show_settings(self, checked):
        self._pages.setCurrentIndex(int(checked))
        text = "返回拍摄" if checked else "相机设置"
        self.settings_button.setText(text)
        self.settings_button.setAccessibleName(text)
        set_symbol(self.settings_button, "close" if checked else "settings", INK, 17)
        self.settings_button.setToolTip("显示材料与拍摄进度" if checked else "相机参数、图像处理与设备连接")
        if not checked:
            self.view.setFocus()

    def _show_devices(self):
        self.settings_button.setChecked(True)
        self.param_tabs.setCurrentIndex(2)
        self.lst_devices.setFocus()

    def _build_shutter(self) -> QVBoxLayout:
        # 与右栏在同一次布局中计算，避免提示换行或小窗口改边距时快门短暂跳动。
        stack = QVBoxLayout()
        stack.setContentsMargins(18, 10, 18, 18)
        stack.setSpacing(10)
        self.banner = CaptureStatus(self.rail)
        self.manual_hint = CaptureStatus(self.rail)
        stack.addWidget(self.banner)
        stack.addWidget(self.manual_hint)
        self.btn_snap = button("抓拍", symbol="camera", role="primary", color=ON_PRIMARY, size=24,
                               tip="按一次空格或单击抓拍，拍摄当前位置")
        self.btn_snap.setObjectName("shutter")
        self.btn_snap.setFixedHeight(56)
        key = QLabel("空格", self.btn_snap)
        key.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        themed(key, f"color:white; border:1px solid {KEY_EDGE}; border-radius:4px;"
                          "font-size:12px; padding:1px 6px;")
        key.setFixedSize(42, 24)
        key.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cap = QHBoxLayout(self.btn_snap)
        cap.setContentsMargins(0, 0, 16, 0)
        cap.addStretch()
        cap.addWidget(key)
        self.space_key = key
        self.btn_snap.setAccessibleDescription("每次空格拍一张，正在输入或弹出对话框时不可用。")
        stack.addWidget(self.btn_snap)
        self.btn_snap.setEnabled(False)
        key.hide()
        return stack

    def _build_task(self) -> QWidget:
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(19, 14, 19, 8)
        body.setSpacing(13)
        heading = QHBoxLayout()
        heading.addWidget(label("拍摄任务", "section"), 1)
        heading.addWidget(self.spike_panel.btn_reset)
        body.addLayout(heading)
        choice = QWidget()
        choice.setObjectName("choice")
        row = QHBoxLayout(choice)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        self.btn_prefix_manual = button("手输挂牌", role="segment")
        self.btn_prefix_qr = button("扫码识别", role="segment")
        self.btn_prefix_custom = button("自定义材料", role="segment")
        self.prefix_source_group = QButtonGroup(self.btn_prefix_manual)
        self.prefix_source_group.setExclusive(True)
        for item in (self.btn_prefix_qr, self.btn_prefix_manual, self.btn_prefix_custom):
            item.setCheckable(True)
            self.prefix_source_group.addButton(item)
            row.addWidget(item, 1)
        self.btn_prefix_manual.setChecked(True)
        body.addWidget(choice)
        self.manual_entry = QWidget()
        entry = QGridLayout(self.manual_entry)
        entry.setContentsMargins(0, 0, 0, 0)
        entry.setHorizontalSpacing(8)
        entry.setVerticalSpacing(7)
        self.lbl_population = label("群体")
        self.le_population = QLineEdit()
        self.lbl_prefix = label("材料")
        self.le_prefix = QLineEdit()
        entry.addWidget(self.lbl_population, 0, 0)
        entry.addWidget(self.le_population, 0, 1, 1, 2)
        entry.addWidget(self.lbl_prefix, 1, 0)
        entry.addWidget(self.le_prefix, 1, 1)
        entry.addWidget(self.spike_panel.btn_start, 1, 2)
        entry.setColumnStretch(1, 1)
        body.addWidget(self.manual_entry)

        keys = QHBoxLayout()
        self.lbl_bearer_key = label("Bearer 密钥")
        self.le_bearer_key = QLineEdit()
        self.le_bearer_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.le_bearer_key.setPlaceholderText("仅本次运行有效")
        self.lbl_bearer_key.setBuddy(self.le_bearer_key)
        self.le_bearer_key.editingFinished.connect(self._register_progress_key)
        keys.addWidget(self.lbl_bearer_key)
        keys.addWidget(self.le_bearer_key, 1)
        body.addLayout(keys)

        # 年份和地点跟随挂牌解析，保留原有缓存、填充和查询接口。
        self.sp_planting_year = QSpinBox(content)
        self.sp_planting_year.setRange(1900, 2200)
        self.sp_planting_year.setValue(datetime.now().year)
        self.sp_planting_year.hide()
        self.cb_planting_location = QComboBox(content)
        self.cb_planting_location.setEditable(True)
        self.cb_planting_location.hide()
        if self.reporter:
            recent = self.reporter.outbox.get('scope_' + self.mode, {})
            self.sp_planting_year.setValue(recent.get('year', datetime.now().year))
            self.cb_planting_location.setEditText(recent.get('location', ''))
        self.sp_planting_year.valueChanged.connect(self._refresh_source_options)
        self.sp_repeat = self.cb_side = None

        self.material_area = meta = QWidget()
        meta.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        identity = QVBoxLayout(meta)
        identity.setContentsMargins(0, 0, 0, 0)
        identity.setSpacing(5)
        self.material_name = FittingLabel("", "code", middle=True)
        self.material_row = FittingLabel("", "name", middle=True)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.material_row.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.material_row.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.material_row.setMaximumWidth(150)
        self.material_row.setMinimumWidth(72)
        self.material_name.hide()
        self.material_row.hide()
        header.addWidget(self.material_name, 1)
        header.addWidget(self.material_row)
        identity.addLayout(header)
        self.lbl_planting_info = WrappingLabel("请扫码或输入挂牌号，联网确认田间行后开始。", "muted")
        self.material_info = InfoButton("材料详情")
        codes = QHBoxLayout()
        codes.setSpacing(6)
        codes.addWidget(self.lbl_planting_info, 1)
        codes.addWidget(self.material_info)
        identity.addLayout(codes)
        body.addWidget(meta)
        body.addWidget(rule())
        body.addWidget(self.spike_panel)
        body.addWidget(rule())

        output = QHBoxLayout()
        output.addWidget(label("照片保存", "section"), 1)
        self.cb_format = ChoiceBox()
        self.cb_format.addItems(["PNG", "JPG", "TIFF"])
        self.cb_format.setCurrentText(self._preferred_format)
        self.cb_format.setAccessibleName("文件格式")
        self.cb_format.setMinimumWidth(85)
        output.addWidget(self.cb_format)
        body.addLayout(output)
        folder = QHBoxLayout()
        folder.setSpacing(7)
        folder.addWidget(glyph("folder", MUTED, 17))
        self.lbl_save_dir = FittingLabel("未设置保存目录", "file", middle=True)
        self.btn_choose_dir = button("选择目录", role="link", tip="设置本页照片的保存根目录")
        folder.addWidget(self.lbl_save_dir, 1)
        folder.addWidget(self.btn_choose_dir)
        body.addLayout(folder)
        self.cb_sound = QCheckBox("质量通过后提示音")
        self.cb_sound.setToolTip("听到提示后可以切换姿势，照片仍在后台保存。")
        body.addWidget(self.cb_sound)
        body.addStretch(1)
        self.sync_section = QWidget()
        section = QVBoxLayout(self.sync_section)
        section.setContentsMargins(0, 0, 0, 0)
        section.addWidget(rule())
        sync = QHBoxLayout()
        sync.setSpacing(6)
        self.lbl_sync = WrappingLabel("拍照统计已就绪", "muted")
        self.btn_sync_retry = button("补传记录", role="link")
        self.btn_sync_retry.clicked.connect(self._retry_progress_sync)
        sync.addWidget(self.lbl_sync, 1)
        sync.addWidget(self.btn_sync_retry)
        section.addLayout(sync)
        body.addWidget(self.sync_section)
        self.sync_section.hide()
        return content

    @staticmethod
    def _wrap_scroll(inner: QWidget) -> QScrollArea:
        """右栏仅在高度不足时纵向滚动，快门和当前操作提示独立常驻。"""
        sa = QScrollArea()
        # 未访问过的设置页也以能容纳数值输入框的宽度初始化。
        sa.setMinimumWidth(324)
        sa.setWidgetResizable(True)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setWidget(inner)
        return sa

    def _build_device_ops_group(self) -> QGroupBox:
        gb = QGroupBox("设备操作")
        lay = QHBoxLayout(gb)
        self.btn_refresh = QPushButton("刷新设备")
        self.btn_connect = QPushButton("连接")
        self.btn_disconnect = QPushButton("断开")
        for b in (self.btn_refresh, self.btn_connect, self.btn_disconnect):
            lay.addWidget(b)
        return gb

    def _build_device_list_group(self) -> QGroupBox:
        gb = QGroupBox("设备列表")
        lay = QVBoxLayout(gb)
        self.lst_devices = QListWidget()
        self.lst_devices.setAccessibleName("可用相机")
        lay.addWidget(self.lst_devices)
        return gb

    def _build_device_info_group(self) -> QGroupBox:
        gb = QGroupBox("设备信息")
        lay = QVBoxLayout(gb)
        lay.setSpacing(3)
        self.lbl_model = QLabel("设备型号: -")
        self.lbl_transport = QLabel("接口: -")
        self.lbl_manufacturer = QLabel("制造商: -")
        self.lbl_serial = QLabel("SN: -")
        for lab in (self.lbl_model, self.lbl_transport,
                    self.lbl_manufacturer, self.lbl_serial):
            lab.setObjectName("muted")
            lab.setTextFormat(Qt.TextFormat.PlainText)
            lab.setWordWrap(True)
            lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lay.addWidget(lab)
        return gb

    def _build_param_tabs(self) -> QTabWidget:
        tabs = QTabWidget()
        for page, title in ((self._build_camera_param_tab(), "相机参数"),
                            (self._build_image_process_tab(), "图像处理")):
            grid = page.layout()
            for row in range(grid.rowCount()):
                key = grid.itemAtPosition(row, 0)
                field = grid.itemAtPosition(row, 1)
                if (key and field and isinstance(key.widget(), QLabel)
                        and isinstance(field.widget(), (QAbstractSpinBox, QComboBox))):
                    key.widget().setBuddy(field.widget())
                    field.widget().setAccessibleName(key.widget().text().rstrip(":"))
            tabs.addTab(self._wrap_scroll(page), title)
        devices = QWidget()
        layout = QVBoxLayout(devices)
        layout.setContentsMargins(12, 16, 12, 12)
        layout.setSpacing(12)
        layout.addWidget(self._build_device_ops_group())
        device_list = self._build_device_list_group()
        device_list.setMinimumHeight(125)
        layout.addWidget(device_list, 1)
        layout.addWidget(self._build_device_info_group())
        layout.addWidget(self.btn_single)
        tabs.addTab(self._wrap_scroll(devices), "设备")
        return tabs

    def _build_camera_param_tab(self) -> QWidget:
        w = QWidget()
        lay = QGridLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setVerticalSpacing(10)

        r = 0
        lay.addWidget(QLabel("曝光时间(μs):"), r, 0)
        self.sp_exposure = DecimalBox()
        self.sp_exposure.setRange(1.0, 10_000_000.0)
        self.sp_exposure.setDecimals(2)
        self.sp_exposure.setValue(8000.0)
        self.sp_exposure.setKeyboardTracking(False)
        lay.addWidget(self.sp_exposure, r, 1, 1, 2)

        r += 1
        lay.addWidget(QLabel("增益:"), r, 0)
        self.sp_gain = DecimalBox()
        self.sp_gain.setRange(0.0, 30.0)
        self.sp_gain.setDecimals(2)
        self.sp_gain.setValue(0.0)  # 默认增益 0,连相机后会强制写回相机
        self.sp_gain.setKeyboardTracking(False)
        lay.addWidget(self.sp_gain, r, 1, 1, 2)

        r += 1
        lay.addWidget(QLabel("白平衡模式:"), r, 0)
        self.cb_wb = ChoiceBox()
        # data 用枚举字符串,避数值依赖
        self.cb_wb.addItem("手动 (Off)", "Off")
        self.cb_wb.addItem("自动连续 (Continuous)", "Continuous")
        lay.addWidget(self.cb_wb, r, 1, 1, 2)

        r += 1
        self.btn_wb_once = QPushButton("一键白平衡")
        self.btn_wb_once.setToolTip(
            "对当前画面执行一次自动白平衡校准。\n"
            "需要相机已在采集状态(连续采集开启),把白色参考物或色卡放在画面中再点。\n"
            "校准后会切回手动并锁定本次结果,同时保存为用户白平衡(下次启动自动加载)。"
        )
        lay.addWidget(self.btn_wb_once, r, 0, 1, 2)

        self.btn_wb_restore = QPushButton("恢复出厂")
        self.btn_wb_restore.setToolTip(
            "丢弃当前的用户白平衡,回到软件出厂默认值。"
        )
        lay.addWidget(self.btn_wb_restore, r, 2)

        r += 1
        self.lbl_wb_preset = QLabel("白平衡来源: —")
        self.lbl_wb_preset.setWordWrap(True)
        self.lbl_wb_preset.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        themed(self.lbl_wb_preset, f"color: {MUTED}; font-size: 12px;")
        lay.addWidget(self.lbl_wb_preset, r, 0, 1, 3)

        r += 1
        # 手动 R/G/B 增益(整数节点,典型 0-4095,1024 ≈ unity)
        lay.addWidget(QLabel("R 增益:"), r, 0)
        self.sp_wb_r = IntegerBox()
        self.sp_wb_r.setRange(0, 4095)
        self.sp_wb_r.setSingleStep(16)
        self.sp_wb_r.setKeyboardTracking(False)
        lay.addWidget(self.sp_wb_r, r, 1, 1, 2)

        r += 1
        lay.addWidget(QLabel("G 增益:"), r, 0)
        self.sp_wb_g = IntegerBox()
        self.sp_wb_g.setRange(0, 4095)
        self.sp_wb_g.setSingleStep(16)
        self.sp_wb_g.setKeyboardTracking(False)
        lay.addWidget(self.sp_wb_g, r, 1, 1, 2)

        r += 1
        lay.addWidget(QLabel("B 增益:"), r, 0)
        self.sp_wb_b = IntegerBox()
        self.sp_wb_b.setRange(0, 4095)
        self.sp_wb_b.setSingleStep(16)
        self.sp_wb_b.setKeyboardTracking(False)
        lay.addWidget(self.sp_wb_b, r, 1, 1, 2)

        r += 1
        lay.addWidget(QLabel("图像旋转角度:"), r, 0)
        self.cb_rotate = ChoiceBox()
        for d in (0, 90, 180, 270):
            self.cb_rotate.addItem(f"{d}°", d)
        self.cb_rotate.setCurrentIndex(self.cb_rotate.findData(180))
        lay.addWidget(self.cb_rotate, r, 1, 1, 2)

        r += 1
        lay.setRowStretch(r, 1)
        return w

    def _build_image_process_tab(self) -> QWidget:
        w = QWidget()
        lay = QGridLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setVerticalSpacing(10)

        _ISP_TIP = (
            "本相机在 BayerBG8 像素格式下相机端 ISP 关闭,该参数无法修改。\n"
            "项目走色卡校正路线 — 保存的图保持 raw,后期用色卡做严格颜色校正。"
        )

        r = 0
        lay.addWidget(QLabel("亮度:"), r, 0)
        self.sp_brightness = IntegerBox()
        self.sp_brightness.setRange(0, 4095)
        self.sp_brightness.setValue(50)
        self.sp_brightness.setKeyboardTracking(False)
        self.sp_brightness.setToolTip(_ISP_TIP)
        lay.addWidget(self.sp_brightness, r, 1)

        r += 1
        lay.addWidget(QLabel("Gamma:"), r, 0)
        self.sp_gamma = DecimalBox()
        self.sp_gamma.setRange(0.0, 4.0)
        self.sp_gamma.setDecimals(2)
        self.sp_gamma.setValue(1.0)
        self.sp_gamma.setKeyboardTracking(False)
        self.sp_gamma.setToolTip(_ISP_TIP)
        lay.addWidget(self.sp_gamma, r, 1)

        r += 1
        lay.addWidget(QLabel("色度:"), r, 0)
        self.sp_saturation = IntegerBox()
        self.sp_saturation.setRange(0, 4095)
        self.sp_saturation.setValue(128)
        self.sp_saturation.setKeyboardTracking(False)
        self.sp_saturation.setToolTip(_ISP_TIP)
        lay.addWidget(self.sp_saturation, r, 1)

        r += 1
        lay.addWidget(QLabel("对比度:"), r, 0)
        self.sp_contrast = IntegerBox()
        self.sp_contrast.setRange(0, 4095)
        self.sp_contrast.setValue(50)
        self.sp_contrast.setKeyboardTracking(False)
        self.sp_contrast.setToolTip(_ISP_TIP)
        lay.addWidget(self.sp_contrast, r, 1)

        r += 1
        lay.addWidget(QLabel("锐度:"), r, 0)
        self.sp_sharpness = IntegerBox()
        self.sp_sharpness.setRange(0, 4095)
        self.sp_sharpness.setValue(0)
        self.sp_sharpness.setKeyboardTracking(False)
        self.sp_sharpness.setToolTip(_ISP_TIP)
        lay.addWidget(self.sp_sharpness, r, 1)

        r += 1
        lay.addWidget(QLabel("帧率:"), r, 0)
        self.lbl_fps = QLabel("-")
        lay.addWidget(self.lbl_fps, r, 1)

        r += 1
        lay.addWidget(QLabel("像素格式:"), r, 0)
        self.lbl_pixel = QLabel("-")
        lay.addWidget(self.lbl_pixel, r, 1)

        r += 1
        self.btn_reload_params = QPushButton("获取参数")
        lay.addWidget(self.btn_reload_params, r, 0, 1, 2)

        # ---- 平场校正(FFC) ----
        r += 1
        sep = QLabel("光场校正(去暗角)")
        themed(sep, f"color: {INK}; font-weight: 500; margin-top: 8px;")
        lay.addWidget(sep, r, 0, 1, 2)

        r += 1
        self.btn_capture_dark = QPushButton("采集暗场")
        self.btn_capture_dark.setToolTip(
            "盖镜头盖(或关掉光源),用当前曝光/增益采集一张暗场。\n"
            "暗场用于扣除相机暗电流和读出噪声,可选(短曝光下贡献小)。\n"
            "采集前请确保曝光/增益已锁定为实际工作值。"
        )
        lay.addWidget(self.btn_capture_dark, r, 0)

        self.btn_capture_flat = QPushButton("采集亮场")
        self.btn_capture_flat.setToolTip(
            "把均匀白板(或灰板)完整盖住视野,曝光不要饱和(亮度 128-230)。\n"
            "采集后保存到 calibration/ 目录,下次启动自动加载。\n"
            "若已采暗场,会自动按 (F-D) 公式计算 gain。"
        )
        lay.addWidget(self.btn_capture_flat, r, 1)

        r += 1
        self.cb_ffc_enable = QCheckBox("启用校正")
        self.cb_ffc_enable.setChecked(True)
        self.cb_ffc_enable.setEnabled(False)  # 没参考时禁用
        lay.addWidget(self.cb_ffc_enable, r, 0)

        self.cb_save_raw = QCheckBox("同时存原图(_raw)")
        self.cb_save_raw.setChecked(False)
        self.cb_save_raw.setToolTip("勾上后,抓拍会额外保存一张未校正的原图,文件名加 _raw 后缀")
        lay.addWidget(self.cb_save_raw, r, 1)

        r += 1
        self.btn_clear_flat = QPushButton("清除参考")
        lay.addWidget(self.btn_clear_flat, r, 0, 1, 2)

        r += 1
        self.lbl_ffc_status = QLabel("校正状态: 未采集参考")
        themed(self.lbl_ffc_status, f"color: {MUTED}; font-size: 12px;")
        lay.addWidget(self.lbl_ffc_status, r, 0, 1, 2)

        # ---- 图像质量(BRISQUE)----
        r += 1
        sep2 = QLabel("图像质量(BRISQUE)")
        themed(sep2, f"color: {INK}; font-weight: 500; margin-top: 8px;")
        lay.addWidget(sep2, r, 0, 1, 2)

        r += 1
        self.lbl_brisque_last = QLabel("本张: —")
        self.lbl_brisque_last.setStyleSheet("font-size: 14px; font-weight: 600;")
        lay.addWidget(self.lbl_brisque_last, r, 0, 1, 2)

        r += 1
        lay.addWidget(QLabel("不合格阈值:"), r, 0)
        self.sp_brisque_threshold = DecimalBox()
        self.sp_brisque_threshold.setRange(1.0, 100.0)
        self.sp_brisque_threshold.setDecimals(1)
        self.sp_brisque_threshold.setSingleStep(1.0)
        self.sp_brisque_threshold.setValue(DEFAULT_THRESHOLD)
        self.sp_brisque_threshold.setKeyboardTracking(False)
        self.sp_brisque_threshold.setToolTip(
            "BRISQUE 分数 > 此阈值视为不合格,会提示重拍。\n"
            f"分数越低越好;阈值越小越严格。默认 {DEFAULT_THRESHOLD:.0f}。"
        )
        lay.addWidget(self.sp_brisque_threshold, r, 1)

        r += 1
        self.lbl_brisque_stats = QLabel(f"最近 0 张 | 阈值 {DEFAULT_THRESHOLD:.0f}")
        themed(self.lbl_brisque_stats, f"color: {MUTED}; font-size: 12px;")
        lay.addWidget(self.lbl_brisque_stats, r, 0, 1, 2)

        r += 1
        self.lbl_brisque_hint = QLabel(
            "评分原理:BRISQUE 越低越好(0=最佳,超过阈值不合格)\n"
            "日志: logs/capture_log.csv"
        )
        themed(self.lbl_brisque_hint, f"color: {MUTED}; font-size: 12px;")
        self.lbl_brisque_hint.setWordWrap(True)
        lay.addWidget(self.lbl_brisque_hint, r, 0, 1, 2)
        for report in (self.lbl_ffc_status, self.lbl_brisque_last, self.lbl_brisque_stats,
                       self.lbl_brisque_hint, self.lbl_pixel):
            report.setWordWrap(True)
            report.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        r += 1
        lay.setRowStretch(r, 1)
        return w

    # ============================== 信号绑定 ==============================

    def _bind_signals(self) -> None:
        self.gallery.target = self.reps
        self.gallery.viewer.retake_control.tab = self
        self.spike_panel.edit_reps.clicked.connect(self._edit_reps)
        self.btn_refresh.clicked.connect(self.refresh_devices)
        self.btn_connect.clicked.connect(self.connect_device)
        self.btn_disconnect.clicked.connect(self.disconnect_device)

        self.btn_stream.setToolTip(
            "连续采集时保持电脑唤醒，防止屏幕因空闲变暗或关闭。\n"
            "停止采集后恢复正常节能，并暂停自动识别。"
        )
        self.btn_stream.clicked.connect(self.toggle_streaming)
        self.btn_single.clicked.connect(self.single_capture)
        self.btn_snap.clicked.connect(self.snap)

        self.btn_choose_dir.clicked.connect(self.choose_save_dir)
        self.btn_reload_params.clicked.connect(self.reload_params_from_camera)
        self.btn_prefix_manual.toggled.connect(
            lambda checked: self._set_prefix_source("manual") if checked else None
        )
        self.btn_prefix_qr.toggled.connect(
            lambda checked: self._set_prefix_source("qr") if checked else None
        )
        self.btn_prefix_custom.toggled.connect(
            lambda checked: self._set_prefix_source("custom") if checked else None
        )
        self.btn_prefix_custom.setToolTip("无挂牌时，手填群体和材料，仅保存在本机")
        self.lbl_population.setBuddy(self.le_population)
        self.lbl_prefix.setBuddy(self.le_prefix)
        self.le_population.setAccessibleName("群体名称")
        self.le_population.setPlaceholderText("输入群体名称")
        self.le_population.setToolTip("用作群体文件夹名。拍完一份后保留，换群体时请修改。")
        self.le_population.returnPressed.connect(self.le_prefix.setFocus)
        self.le_prefix.returnPressed.connect(self.spike_panel.btn_start.click)
        self.le_bearer_key.textChanged.connect(self.bearer_key_changed.emit)
        self.le_bearer_key.textChanged.connect(self._key_changed)

        # BRISQUE 阈值
        self.sp_brisque_threshold.valueChanged.connect(self._on_brisque_threshold_changed)

        # 平场校正控件
        self.btn_capture_dark.clicked.connect(self._capture_dark_field)
        self.btn_capture_flat.clicked.connect(self._capture_flat_field)
        self.btn_clear_flat.clicked.connect(self._clear_flat_field)
        self.cb_ffc_enable.toggled.connect(self._on_ffc_toggled)

        self.sp_exposure.editingFinished.connect(
            lambda: self._safe_set_float("ExposureTime", self.sp_exposure.value())
        )
        self.sp_gain.editingFinished.connect(
            lambda: self._safe_set_float("Gain", self.sp_gain.value())
        )
        self.cb_wb.currentIndexChanged.connect(
            lambda _: self._safe_set_enum_string("BalanceWhiteAuto", self.cb_wb.currentData())
        )
        self.btn_wb_once.clicked.connect(self._trigger_wb_once)
        self.btn_wb_restore.clicked.connect(self._restore_factory_wb)
        self.sp_wb_r.editingFinished.connect(
            lambda: self._set_balance_ratio("Red", int(self.sp_wb_r.value()))
        )
        self.sp_wb_g.editingFinished.connect(
            lambda: self._set_balance_ratio("Green", int(self.sp_wb_g.value()))
        )
        self.sp_wb_b.editingFinished.connect(
            lambda: self._set_balance_ratio("Blue", int(self.sp_wb_b.value()))
        )
        self.cb_rotate.currentIndexChanged.connect(self._on_rotation_changed)

        self.sp_brightness.editingFinished.connect(
            lambda: self._safe_set_int("Brightness", self.sp_brightness.value())
        )
        self.sp_gamma.editingFinished.connect(
            lambda: self._safe_set_float("Gamma", self.sp_gamma.value())
        )
        self.sp_saturation.editingFinished.connect(
            lambda: self._safe_set_int("Saturation", self.sp_saturation.value())
        )
        self.sp_contrast.editingFinished.connect(
            lambda: self._safe_set_int("Contrast", self.sp_contrast.value())
        )
        self.sp_sharpness.editingFinished.connect(
            lambda: self._safe_set_int("Sharpness", self.sp_sharpness.value())
        )

    # ============================== 品种名来源 ==============================

    def _pending(self):
        # 工作线程移除任务后，主线程可能还没收到最后一个 saved 事件。
        return bool(self._outstanding or self.pipeline.owner_pending(self._owner))

    def tag_locked(self):
        return (self._pending() or self.spike_panel.locked or
                (not self.auto.enabled and (self.spike_panel.workflow.active or self._qr_request_pending)))

    def set_registration(self, person):
        if not self.tag_locked() and person != self._person:
            self._person = dict(person) if person else None
            self.auto.invalidate()

    def set_tag_source(self, offline, database, photographer_id, error=""):
        """换库、换人、切联网方式均让已发出的预查失效。"""
        if self.tag_locked():
            return
        self.auto.invalidate()
        self._offline = offline
        self._tag_db = database
        self._offline_photographer_id = photographer_id
        self._tag_db_error = error
        self._invalidate_qr_request()
        self._clear_tag_identity()
        self.view.clear_qr_outline()
        if offline:
            self._deferred_bearer_key = None
            self.le_bearer_key.clear()
        if self._prefix_source == "qr":
            self.le_prefix.clear()
        if self._save_root:
            self._save_dir = self._save_root
            self.lbl_save_dir.setText(str(self._save_root))
            self.lbl_save_dir.setToolTip(str(self._save_root))
        self._sync_gallery_context()
        self._refresh_sync_status()

    def _key_changed(self):
        if self.auto.enabled and not self.tag_locked():
            self.auto.invalidate()

    def set_bearer_key(self, value: str) -> None:
        """由另一个页签同步 Bearer 密钥；阻断信号以避免回发循环。"""
        if self.tag_locked():
            self._deferred_bearer_key = value
            return
        if value == self.le_bearer_key.text():
            return
        if self._qr_request_pending:
            self._invalidate_qr_request()
            self.view.show_warning("密钥已变更，请重新识别挂牌二维码", 5000)
        blocked = self.le_bearer_key.blockSignals(True)
        try:
            self.le_bearer_key.setText(value)
        finally:
            self.le_bearer_key.blockSignals(blocked)
        self._key_changed()

    @property
    def custom_mode(self):
        return self._prefix_source == "custom"

    @property
    def capture_info(self):
        return self._custom_info if self.custom_mode else self._qr_info

    def _has_capture_identity(self):
        if self.custom_mode:
            storage = self._row_storage
            return bool(self._custom_info and storage and self._active_field_tag_code is None
                        and self._report_context is None and self._qr_info is None
                        and storage.prefix == self._custom_info.accession_no == self.spike_panel.workflow.prefix
                        and storage.folder == self._save_dir and storage.extension == self.cb_format.currentText().lower())
        return bool(self._qr_info and self._active_field_tag_code == self._qr_info.code)

    def _set_prefix_source(self, source: PrefixSource) -> None:
        if source not in ("manual", "qr", "custom"):
            return
        if source != self._prefix_source:
            if self.tag_locked():
                return
            self.auto.invalidate(release=True)
            self.auto.last_manual = None
            reset_gallery(self.gallery)
            self.gallery.rebuild()
            self._prefix_source = source
            self.reps = self._custom_reps if self.custom_mode else self._tag_reps
            self.gallery.target = self.reps
            repetitions.configure_panel(self.spike_panel, self.reps)
            self._status("", side=True)
            self.spike_panel.set_automatic(source == "qr", custom=self.custom_mode)
            self._draw_empty_identity()
            self.auto.render()
            self._update_prefix_source_controls()
            self._restore_capture_focus()
            self._refresh_sync_status()
            self._refresh_capture_capacity()
            return
        self._update_prefix_source_controls()

    def _update_prefix_source_controls(self) -> None:
        locked = self.tag_locked()
        qr_mode = self.auto.enabled
        custom = self.custom_mode
        self.btn_prefix_manual.setEnabled(not locked)
        self.btn_prefix_qr.setEnabled(not locked)
        self.btn_prefix_custom.setEnabled(not locked)
        self.lbl_population.setVisible(custom)
        self.le_population.setVisible(custom)
        self.le_population.setEnabled(custom and not locked)
        self.lbl_prefix.setVisible(self.classic or custom)
        self.le_prefix.setAccessibleName("材料名称或编号" if custom else "挂牌编号")
        self.le_prefix.setPlaceholderText("材料名称或编号" if custom else "输入挂牌编号，回车开始")
        self.le_prefix.setToolTip("材料名称或编号将用作照片文件名。回车开始。" if custom
                                  else "如 PCJ1。回车与点击开始相同，核对挂牌后才可抓拍。")
        self.spike_panel.btn_start.setToolTip("确认群体和材料，从首个未拍位置开始" if custom
                                             else "查询挂牌并定位到首个未拍位置")
        self.le_prefix.setEnabled(not locked and not qr_mode)
        if self.classic:
            self.lbl_prefix.setText("材料" if custom else "挂牌编号")
            for widget in (self.lbl_scope, self.sp_planting_year, self.cb_planting_location):
                widget.setVisible(not custom)
        else:
            self.manual_entry.setVisible(not qr_mode and not self.spike_panel.workflow.active)
            if qr_mode:
                self.manual_hint.hide()
        personal = not self._device and not self._offline and not custom
        self.lbl_bearer_key.setVisible(bool(personal))
        self.le_bearer_key.setVisible(bool(personal))
        self.le_bearer_key.setEnabled(bool(personal and not locked))
        self.sp_planting_year.setEnabled(False)
        self.cb_planting_location.setEnabled(False)
        self.tag_lock_changed.emit()

    def _finish_tag_lookup(self):
        self._qr_timeout_timer.stop()
        self._qr_timeout_request_id = None
        self._tag_retry_timer.stop()
        self._tag_retry = None
        self._tag_transport_errors = 0
        for future in self._lookup_futures:
            future.cancel()
        self._lookup_futures.clear()

    def _set_qr_request_pending(self, pending: bool) -> None:
        self._qr_request_pending = bool(pending)
        if not pending:
            self.auto.reopening = None
            self._finish_tag_lookup()
        if self.spike_panel is not None:
            self.spike_panel.set_start_busy(self._qr_request_pending)
        self._update_prefix_source_controls()

    def _invalidate_qr_request(self) -> None:
        """让检测线程/网络回调失效，并取消当前网络请求。"""
        self._qr_request_id += 1
        self._qr_request_code = None
        reply = self._qr_reply
        self._qr_reply = None
        self._set_qr_request_pending(False)
        if reply is not None:
            try:
                reply.abort()
            except RuntimeError:
                pass
            reply.deleteLater()

    def _on_preview_cleared(self) -> None:
        self._latest_preview_bgr = None
        self.auto.invalidate()

    def hideEvent(self, event):
        if hasattr(self, "auto") and not self._shutting_down:
            self.auto.invalidate()
        super().hideEvent(event)

    # ============================== 设备 ==============================

    def refresh_devices(self, *, automatic: bool = False) -> list[DeviceInfo] | None:
        if not automatic:
            self.device_control_requested.emit()
        try:
            devs = HikCamera.enumerate()
        except CameraError as e:
            if automatic:
                log.warning("[%s] 自动刷新设备失败: %s", self.mode, e)
                self._status(f"自动刷新设备失败: {e}", side=True)
            else:
                self._err(str(e))
            return None
        self._devices = devs
        self.lst_devices.clear()
        if not devs:
            item = QListWidgetItem("未检测到相机")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.lst_devices.addItem(item)
            self._status("未检测到相机", side=True)
            return devs
        for d in devs:
            self.lst_devices.addItem(QListWidgetItem(d.display))
        self.lst_devices.setCurrentRow(0)
        self._status(f"已发现 {len(devs)} 台相机", side=True)
        return devs

    def connect_device(self, *, automatic: bool = False) -> bool:
        if not automatic:
            self.device_control_requested.emit()
        if self.camera.is_connected():
            return True
        row = self.lst_devices.currentRow()
        if row < 0 or row >= len(self._devices):
            if not automatic:
                self._err("请先在设备列表中选择一台相机")
            return False
        try:
            info = self.camera.connect(self._devices[row].index, single_device_only=automatic)
        except CameraError as e:
            if automatic:
                raise
            self._err(str(e))
            return False
        self._connected_info = info
        self._fill_device_info(info)
        self.reload_params_from_camera()
        # 默认增益强制为 0:
        #   1) 先关 GainAuto(若 Continuous 会立刻把 Gain 拉回去)
        #   2) 写 Gain=0
        #   3) 回读相机实际 Gain → 同步 UI(UI 永远等于相机真实值)
        try:
            self.camera.set_enum_string("GainAuto", "Off")
        except Exception as e:
            log.debug("[%s] GainAuto=Off 失败(节点可能不存在): %s", self.mode, e)
        try:
            self.camera.set_float("Gain", 0.0)
            log.info("[%s] 连接后写 Gain=0.0", self.mode)
        except Exception as e:
            log.warning(
                "[%s] 写 Gain=0 失败 — 相机可能 min>0 或拒绝: %s", self.mode, e
            )
        # 回读 → 同步 UI,UI 反映相机真实状态
        self._loading_params = True
        try:
            self._load_float("Gain", self.sp_gain)
            v = self.camera.get_float("Gain")
            if v is not None:
                log.info("[%s] Gain 回读 = %.3f (range %.2f-%.2f)",
                         self.mode, v[0], v[1], v[2])
        finally:
            self._loading_params = False
        # 应用用户/出厂白平衡预设
        wb, source = wb_config.active_wb()
        log.info("[%s] 连接后应用白平衡: %s (来源=%s)", self.mode, wb, source)
        self._apply_wb_to_camera(wb)
        self._refresh_metadata_enum_cache()
        self._refresh_wb_preset_label()
        self._update_button_states()
        self._status("相机已连接", side=True)
        return True

    def disconnect_device(self) -> None:
        self.device_control_requested.emit()
        if self._stream is not None:
            self._stop_stream()
        if self.camera.is_connected():
            try:
                self.camera.disconnect()
            except CameraError as e:
                self._err(str(e))
        self.view.clear_display()
        self._clear_metadata_camera_cache()
        self._connected_info = None
        self._fill_device_info(None)
        self._update_button_states()
        self._status("相机已断开", side=True)

    def move_camera_to(self, other) -> None:
        """移交同一已打开的相机。调用者先等旧线程释放所有 SDK 图像缓冲。"""
        if self._stream is not None or other._stream is not None or self._snap_in_flight:
            raise RuntimeError("相机仍在取帧")
        if not self.camera.is_connected() or other.camera.is_connected():
            raise RuntimeError("相机状态已变化，请刷新设备")
        info = self._connected_info or getattr(self.camera, "device", None)
        self.camera, other.camera = other.camera, self.camera
        self._connected_info, other._connected_info = None, info
        other._devices = list(self._devices)
        other.lst_devices.clear()
        for dev in other._devices:
            other.lst_devices.addItem(QListWidgetItem(dev.display))
        selected = next((i for i, d in enumerate(other._devices)
                         if d == info or (info and info.serial and d.serial == info.serial)), -1)
        other.lst_devices.setCurrentRow(selected)
        for tab in (self, other):
            tab.view.clear_display()
            tab._clear_metadata_camera_cache()
            tab._update_button_states()
        self._fill_device_info(None)
        other._fill_device_info(info)
        # 保持真实曝光、增益与白平衡，不重复运行首次连接的参数初始化。
        other.reload_params_from_camera()
        other._refresh_wb_preset_label()

    def _fill_device_info(self, info: Optional[DeviceInfo]) -> None:
        if info is None:
            self.lbl_model.setText("设备型号: -")
            self.lbl_transport.setText("接口: -")
            self.lbl_manufacturer.setText("制造商: -")
            self.lbl_serial.setText("SN: -")
        else:
            self.lbl_model.setText(f"设备型号: {info.model}")
            extra = f" / {info.ip}" if info.ip else ""
            self.lbl_transport.setText(f"接口: {info.transport}{extra}")
            self.lbl_manufacturer.setText(f"制造商: {info.manufacturer or '-'}")
            self.lbl_serial.setText(f"SN: {info.serial or '-'}")

    # ============================== 采集 ==============================

    def toggle_streaming(self) -> None:
        self.device_control_requested.emit()
        if self._stream is not None:
            self._stop_stream()
            return
        self.start_streaming()

    def start_streaming(self) -> None:
        """只启动、不切换状态，供启动自动流程安全复用。"""
        if self._stream is not None or self._closing or self._shutting_down:
            return
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        self._stream = StreamWorker(self.camera, correction=self.correction, parent=self)
        self._stream.frame_ready.connect(self._on_frame)
        self._stream.error.connect(self._on_stream_error)
        self._stream.power_warning.connect(self._on_power_warning)
        self._stream.finished.connect(self._on_stream_finished)
        self._stream.start()
        self.btn_stream.setText("停止采集")
        self._update_button_states(streaming=True)
        self._status("正在采集图像")

    def _stop_stream(self) -> None:
        if self._stream is None:
            return
        s = self._stream
        self._stream = None
        if not self._shutting_down:
            self._on_preview_cleared()
        s.stop()
        s.wait(2000)
        # 断开所有信号 + 交还 Qt 删除 — 否则 parent=self 会让旧 QThread
        # 一直挂在对象树上,反复开关采集会累积泄漏。
        try:
            s.frame_ready.disconnect(self._on_frame)
            s.error.disconnect(self._on_stream_error)
            s.power_warning.disconnect(self._on_power_warning)
            s.finished.disconnect(self._on_stream_finished)
        except (TypeError, RuntimeError):
            pass
        if s.isRunning():
            # 2s 内没退出(SDK 卡在底层取流)— 删一个仍在 run() 的 QThread 会崩。
            # 宁可放任它泄漏(进程退出时随之回收),也不要 deleteLater 触发崩溃。
            log.error("StreamWorker 2s 未停止,放弃删除以避免崩溃")
        else:
            s.setParent(None)
            s.deleteLater()
        self.btn_stream.setText("连续采集")
        self._update_button_states(streaming=False)

    def _on_frame(self, bgr: np.ndarray) -> None:
        # 保存与预览独立；无论显示是否成功都必须归还单槽。
        sender = self.sender()
        stream = sender if isinstance(sender, StreamWorker) else self._stream
        try:
            if stream is self._stream and stream is not None:
                self._show_preview_frame(self._apply_rotation(bgr), getattr(stream, "display_timestamp", None))
        finally:
            if stream is not None:
                stream.display_consumed()

    def _show_preview_frame(self, bgr: np.ndarray, stamp=None) -> None:
        """缓存与画面实际一致的已旋转预览帧。"""
        self._latest_preview_bgr = bgr
        self.view.set_bgr(bgr)
        self.auto.offer(bgr, time.perf_counter() if stamp is None else stamp)

    def _on_power_warning(self, msg: str) -> None:
        if self._stream is not None and self.sender() is self._stream:
            self._status(msg)

    def _on_stream_error(self, msg: str) -> None:
        if self.sender() is not None and self.sender() is not self._stream:
            return
        self._on_preview_cleared()
        log.error("stream error: %s", msg)
        self._status(f"取流异常: {msg}")
        self._err(msg)

    def _on_stream_finished(self) -> None:
        if self.sender() is not None and self.sender() is not self._stream:
            return
        if self._stream is not None:
            self._stream.deleteLater()
            self._stream = None
        self._on_preview_cleared()
        self.btn_stream.setText("连续采集")
        self._update_button_states(streaming=False)

    def single_capture(self) -> None:
        self.device_control_requested.emit()
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        # 抓拍进行中(非取流态下会临时 start/stop_grabbing)时不要再单独取帧,
        # 否则两条主线程路径会互相 start/stop_grabbing 打架,导致超时/漏 free。
        if self._snap_in_flight:
            return
        if self._stream is not None:
            # 已经在采集 → 直接用最新帧刷新显示即可
            bgr = self._stream.latest_bgr
            if bgr is not None:
                self._latest_preview_bgr = self._apply_rotation(bgr)
                self.view.set_bgr(self._latest_preview_bgr)
            return
        try:
            self.camera.start_grabbing()
            result = self.camera.grab_frame_bgr(timeout_ms=2000)
            if result is None:
                self._err("单次采集超时")
                return
            bgr, raw = result
            try:
                self._latest_preview_bgr = self._apply_rotation(bgr)
                self.view.set_bgr(self._latest_preview_bgr)
            finally:
                self.camera.free_frame(raw)
        except CameraError as e:
            self._err(str(e))
        finally:
            try:
                self.camera.stop_grabbing()
            except CameraError:
                pass

    def _estimated_capture_bytes(self) -> int:
        snapshot = self._stream.latest_frame if self._stream else None
        size = snapshot.bgr.nbytes if snapshot is not None else 5120 * 5120 * 3
        return size * (4 if self.correction.enabled and self.cb_save_raw.isChecked() else 3)

    def _edit_reps(self):
        repetitions.edit_reps(self)

    def _restore_capture_focus(self):
        """对话框关闭后归还键盘焦点，仅在应用仍在前台时激活采集窗口。"""
        if (self._closing or self._shutting_down or not self.isVisible()
                or self.gallery.viewer.isVisible() or QApplication.activePopupWidget()
                or QApplication.activeModalWidget()):
            return
        # Qt 有时仍把刚关闭的本页对话框作为活动窗口，直至下一轮窗口激活事件。
        active = QApplication.activeWindow()
        if (active is not None and active is not self.window()
                and (active.isVisible() or (active is not self.gallery.viewer and active.parentWidget() is not self))):
            return
        if QApplication.applicationState() == Qt.ApplicationState.ApplicationActive:
            self.window().activateWindow()
        if not self.auto.enabled and not self.spike_panel.workflow.active and not self._qr_request_pending:
            if self.custom_mode and not self.le_population.text().strip():
                self.le_population.setFocus()
            else:
                self.le_prefix.setFocus()
        else:
            self.view.setFocus()

    def _sync_gallery_context(self) -> None:
        panel = self.spike_panel
        wf = panel.workflow if panel else None
        if self.custom_mode and not (wf and wf.active):
            # 草稿未核对归属，不能用它在上一个群体目录查找照片。
            return
        prefix = wf.prefix if wf and wf.active else self.le_prefix.text().strip()
        total = wf.total if wf and wf.active else 0
        self.gallery.set_context(self._save_dir, prefix, self.mode, total,
                                 self.cb_format.currentText(),
                                 planting_entry_id=self._qr_info.planting_entry_id if self._qr_info else None)

    def _refresh_capture_capacity(self) -> None:
        if self._shutting_down:
            return
        self.auto.tick()
        can_take = self.pipeline.can_accept(self._estimated_capture_bytes())
        panel = self.spike_panel
        wf = panel.workflow if panel else None
        has_step = bool(wf and wf.active and self._has_capture_identity() and wf.current_step() is not None)
        self.btn_snap.setEnabled(self.camera.is_connected() and not self._snap_in_flight
                                 and not self._closing and can_take and has_step and self.auto.allowed())
        if self.classic:
            caption = "抓拍" if can_take else "保存失败，请重试" if self.pipeline.has_failures else "后台保存中，请稍候"
        else:
            caption = "抓拍" if can_take else "暂停抓拍" if self.pipeline.has_failures else "后台保存中"
        if wf and wf.single_retake and self.btn_snap.isEnabled():
            caption = "确认重拍"
        if self.btn_snap.text() != caption:
            self.btn_snap.setText(caption)
            self.btn_snap.setAccessibleName(caption)
        if not self.classic:
            self.space_key.setVisible(self.btn_snap.isEnabled())
            self._update_manual_hint(wf, can_take)
        pending = self._pending()
        if panel:
            panel.set_capture_busy(pending)
            panel.edit_reps.setEnabled(repetitions.can_edit(self))
            self.gallery.viewer.retake_control.refresh()
            if not self.classic:
                panel.set_shutter_ready(self.btn_snap.isEnabled())
            current = wf.current_step() if wf.active and (self.classic or self.btn_snap.isEnabled()) else None
            next_current = (current.rep, current.side) if current else (None, '')
            if next_current != self.gallery.current:
                self.gallery.current = next_current
                self.gallery.list.viewport().update()
                if current and self.gallery._follow and wf.total > repetitions.DEFAULTS[self.mode]:
                    self.gallery.locate_current()
        if self._stream:
            self._stream.set_saving(self.pipeline.pending_count > 0)
        # 固定一轮的保存位置和格式，防止断点续拍检查与在途任务不一致。
        self.btn_choose_dir.setEnabled(not self.tag_locked())
        if not self.classic:
            directory_action = "更换目录" if self._save_dir else "选择目录"
            if self.btn_choose_dir.text() != directory_action:
                self.btn_choose_dir.setText(directory_action)
                self.btn_choose_dir.setAccessibleName(directory_action)
        self.cb_format.setEnabled(not self.tag_locked())

    def _save_failure_detail(self):
        for entry in self.gallery.entries.values():
            if entry.state == "failed":
                reason = entry.message or "写入失败"
                return f"{entry.label}  {reason}\n请在左侧点「重试保存」，成功后再换料。"
        return "请回到保存失败的采集页，在照片栏点「重试保存」。"

    def _position_prompt(self, wf):
        step = wf.current_step()
        retry = wf.retaking or any(
            entry.state == "capture_failed" and (entry.rep, entry.side or "") == (step.rep, step.side)
            for entry in self.gallery.model.entries
        )
        return ("重拍   " if retry else "下一张   ") + position(step)

    def _update_manual_hint(self, wf, can_take):
        hint = self.manual_hint
        if not self.banner.isHidden() or self.auto.enabled:
            hint.hide()
        elif self.pipeline.has_failures:
            hint.present("error", "保存失败，已暂停抓拍", self._save_failure_detail())
        elif not self.camera.is_connected():
            if wf.active:
                hint.present("waiting", "等待连接相机", "连接相机后可继续拍摄。")
            else:
                hint.hide()  # 开机取景区已有连接提示和设备管理入口。
        elif self._qr_request_pending:
            hint.present("reading", "正在查询挂牌", "核对田间行后即可开始。")
        elif self._snap_in_flight:
            hint.present("locked", "正在检查质量", "请暂时保持当前位置。")
        elif not can_take or (wf.active and wf.current_step() is None):
            hint.present("locked", "正在保存", "等待照片保存完成。")
        elif wf.active and self._custom_info:
            hint.present("ready", "自定义材料已就绪", self._position_prompt(wf), position_text=True)
        elif wf.active and self._qr_info:
            hint.present("ready", f"第 {self._qr_info.row_no} 行已就绪",
                         self._position_prompt(wf), position_text=True)
        elif self.custom_mode:
            hint.hide()  # 说明已在输入框下方，给小窗口留出目录选择空间。
        else:
            hint.present("waiting", "等待挂牌", "输入挂牌号后按回车或点「开始」。")

    def snap(self) -> None:
        if (not self.auto.allowed() or QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None):
            return
        if self._device or self.auto.enabled or self.custom_mode:
            problem = self._source_problem()
            if problem:
                if self.auto.enabled:
                    self.auto.reject(self._active_field_tag_code, problem)
                self.view.show_warning(problem, 6000)
                return
        click_t0 = time.perf_counter()
        if self._snap_in_flight or self._closing or self._shutting_down:
            return
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        if not self.pipeline.can_accept(self._estimated_capture_bytes()):
            location = "照片带" if self.classic else "照片栏"
            self._status(f"后台保存中，请稍候；保存失败时请在{location}重试", side=True)
            return
        self._clear_input_focus()
        panel = self.spike_panel
        wf = panel.workflow if panel else None
        active = bool(wf and wf.active)
        if not active or not self._has_capture_identity():
            self._err("请先确认群体和材料并开始采集" if self.custom_mode
                      else "请先扫码或输入挂牌号，确认田间行并开始采集")
            return
        step = wf.current_step() if active else None
        if active and step is None:
            return
        prefix = wf.prefix if active else self.le_prefix.text().strip()
        if not prefix:
            self._err("请先扫码或输入挂牌号，确认田间行")
            return
        if self._save_dir is None and not self._prompt_save_dir():
            return
        if self.auto.enabled and self._report_context is None:
            try:
                self._make_reporting_context(self._qr_info)
            except (ValueError, OSError) as exc:
                self.auto.reject(self._active_field_tag_code, str(exc))
                return
        self._snap_in_flight = True
        self.btn_snap.setEnabled(False)
        try:
            stream = self._stream
            template_frame = stream.latest_frame if stream else self._get_current_frame_snapshot_for_snap()
            if template_frame is None:
                raise RuntimeError("尚未取得相机画面，请稍候再拍")
            ext = self.cb_format.currentText().lower()
            if active:
                path = self._save_dir / wf.filename_for_current(ext)
                overwrite = step.selected_retake
            else:
                serial = naming.next_serial(self._save_dir, prefix)
                reserved = self.pipeline.reserved_paths()
                while True:
                    path = self._save_dir / naming.build_filename(prefix, serial=serial, ext=ext)
                    if path not in reserved and not path.exists():
                        break
                    serial += 1
                overwrite = False
            raw_path = path.with_stem(path.stem + "_raw") if (
                self.correction.enabled and self.cb_save_raw.isChecked()) else None
            if max(len(str(p).encode('utf-16-le')) // 2 for p in (path, raw_path) if p) > 240:
                raise StorageError('照片完整路径过长，请选择更短的保存根目录')
            correction = self.correction.snapshot()
            h,w = template_frame.bgr.shape[:2]
            if self._rotation_deg in (90,270):
                h,w = w,h
            metadata = self._create_capture_metadata(
                frame_snapshot=template_frame, prefix=prefix, workflow_active=active,
                rep=step.rep if step else None, side=step.side or None if step else None,
                path=path, rotation_deg=self._rotation_deg, ffc_applied=correction.enabled,
                output_width=w, output_height=h)
            session = wf.session_id if active else self._owner
            attempt_key = (session, path)
            attempt = self._capture_attempts.get(attempt_key, 0) + 1
            job_id = metadata.capture_id
            get_frame = (lambda: stream.fresh_snapshot(job_id)) if stream else (lambda: template_frame)
            # 在按下快门时取快照。不能从后台保存回调读取下一行或另一页的设置。
            reporting = dict(self._report_context) if self._report_context else None
            if reporting and self._device and self._sync_rep_target:
                reporting["target_reps"] = wf.total
            job = CaptureJob(metadata,self._owner,session,attempt,path,raw_path,
                             get_frame,correction,self.brisque if self._brisque_ok else None,
                             self._brisque_threshold,self._estimated_capture_bytes(),overwrite,
                             submitted_at=click_t0, reporting=reporting,
                             **self.auto.shutter_options(step))
            self._sync_gallery_context()
            if not self.pipeline.submit(job):
                raise RuntimeError("保存队列已满或文件名已被占用，请稍候再拍")
            if not self.classic:
                self.view.clear_retry_warning()
            self._capture_attempts[attempt_key] = attempt
            self._preparing_id = job.id
            self._outstanding.add(job.id)
            self.auto.submitted()
            if active:
                wf.bind_capture(job.id)
            self._refresh_capture_capacity()
        except Exception as exc:
            self._snap_in_flight = False
            self._preparing_id = None
            self._refresh_capture_capacity()
            self._err(str(exc))

    def _refresh_score_color(self):
        self._set_score_color(self._last_score_passed)

    def _set_score_color(self, passed):
        self._last_score_passed = passed
        if self.classic:
            self.lbl_brisque_last.setStyleSheet("color: " + ("#4caf50" if passed else "#ef5350"))
        else:
            themed(self.lbl_brisque_last, f"color: {SUCCESS if passed else ERROR};")

    def _on_pipeline_event(self, event: CaptureEvent) -> None:
        if self._shutting_down:
            return
        if event.owner != self._owner:
            self._refresh_capture_capacity()
            return
        if event.state in ('saved', 'capture_failed'):
            self._outstanding.discard(event.id)
        self.gallery.update_event(event)
        panel = self.spike_panel
        if panel:
            panel.set_capture_busy(self._pending())
        if event.state in ('quality', 'capture_failed'):
            if event.id == self._preparing_id:
                self._snap_in_flight = False
                self._preparing_id = None
        if event.state == 'quality':
            if event.score is not None:
                self._brisque_history.append(event.score)
                self.lbl_brisque_last.setText(f"{event.path.stem}: {event.score:.2f}  "
                                              f"[{'合格' if event.passed else '不合格'}]")
                self._set_score_color(event.passed)
                self._on_brisque_threshold_changed(self._brisque_threshold)
            if event.passed:
                self._play_save_sound()
            else:
                if self.classic:
                    self.view.show_warning(f"{event.path.stem} 质量不合格，请重拍")
                else:
                    self.view.show_warning(f"{event.path.stem} 质量不合格，请重拍", retry=True)
            if event.metadata.workflow_active and panel:
                panel.capture_result(event.session,event.id,passed=event.passed,score=event.score)
            if self.classic and not self.auto.enabled:
                ready = ("可拍下一张" if self.pipeline.can_accept(self._estimated_capture_bytes())
                         else "质量通过，后台保存中请稍候") if event.passed else "请重拍当前视角"
                self._status(f"{ready}；后台待保存 {self.pipeline.pending_count} 张", side=True)
            elif not self.auto.enabled and self.isVisible():
                if not event.passed:
                    self._status("请重拍当前视角", side=True)
                elif (panel and panel.workflow.current_step() is not None
                      and self.pipeline.can_accept(self._estimated_capture_bytes())):
                    self._status("可拍下一张", side=True)
                else:
                    self._status("质量通过，等待保存完成", side=True)
        elif event.state == 'saved':
            if event.metadata.workflow_active and panel:
                panel.capture_result(event.session,event.id,saved=True)
            if (not self.classic and not self.auto.enabled and self.isVisible() and not self._pending()
                    and not panel.workflow.is_complete() and not self.pipeline.has_failures):
                self._status("", side=True)
            if event.score is not None:
                self._append_capture_log(event.path,event.score,event.passed,
                                         event.timings.get('quality_s',0),
                                         threshold=event.threshold,
                                         ffc_enabled=event.metadata.ffc_applied)
            if event.message and '元数据' in event.message:
                self.view.show_warning(event.message, 5000)
        elif event.state == 'failed':
            if event.metadata.workflow_active and panel:
                panel.capture_result(event.session,event.id,save_failed=True)
            if self.classic:
                self.view.show_warning(f"{event.path.stem} 保存失败：{event.message}；请在照片带重试", 5000)
            elif self.isVisible():
                self._status("保存失败，请到左侧照片栏重试", side=True)
        elif event.state == 'capture_failed':
            if event.metadata.workflow_active and panel:
                panel.workflow.cancel_capture(event.session, event.id)
                panel.request_refresh()
            if event.score is not None:
                self._brisque_history.append(event.score)
                self.lbl_brisque_last.setText(f"{event.path.stem}: {event.score:.2f}  [不合格]")
                self._set_score_color(False)
                self._on_brisque_threshold_changed(self._brisque_threshold)
            # 预览只给出处理办法。精确评分及阈值保留在图像处理页和照片详情。
            reason = event.message or "抓拍失败"
            if event.score is not None and "质量不合格" in reason:
                notice = "质量不合格，未保存\n请调整后重拍"
            else:
                notice = f"未保存，{reason}" + ("" if "重拍" in reason else "，请重拍")
            if self.classic:
                self.view.show_warning(f"未保存 · {event.message}，请重拍", 5000)
            else:
                self.view.show_warning(notice, 5000, retry=True)
        self.auto.finished(event)
        self._refresh_capture_capacity()

        if event.state == 'quality' and event.submitted_at:
            log.info("capture ready id=%s ready=%.3fs available=%s frame=%s pending=%s",
                     event.id, time.perf_counter()-event.submitted_at,
                     self.btn_snap.isEnabled(), event.metadata.frame.frame_number,
                     self.pipeline.pending_count)

    def _play_save_sound(self) -> None:
        """质量通过、可切换姿势的提示音(勾选才响)。

        故意不用 winsound.MessageBeep(那是 Windows 对话框那个 'ding',
        和程序里的弹窗音一样,容易混淆)。改用 winsound.Beep 现场合成一段
        双音上升 '叮—咚'(G5→C6),系统里没有这个音,辨识度高。

        winsound.Beep 是阻塞的(两音约 250ms),放后台线程播,不卡 UI。
        """
        if not self.cb_sound.isChecked():
            return
        if sys.platform == "win32":
            def _chime():
                try:
                    import winsound
                    winsound.Beep(784, 100)    # G5
                    winsound.Beep(1047, 160)   # C6(上升,正向"成功"感)
                except Exception:
                    log.debug("提示音播放失败", exc_info=True)
            threading.Thread(target=_chime, daemon=True).start()
        else:
            try:
                QApplication.beep()
            except Exception:
                log.debug("提示音播放失败", exc_info=True)

    # ============================== BRISQUE 回调 ==============================

    def _on_brisque_threshold_changed(self, value: float) -> None:
        """用户改阈值 → 更新内部阈值并刷新统计行。"""
        self._brisque_threshold = float(value)
        if self._brisque_history:
            arr = list(self._brisque_history)
            self.lbl_brisque_stats.setText(
                f"最近 {len(arr)} 张 | 均 {sum(arr) / len(arr):.1f} | "
                f"最差 {max(arr):.1f} | 最好 {min(arr):.1f} | 阈值 {self._brisque_threshold:.0f}"
            )
        else:
            self.lbl_brisque_stats.setText(f"最近 0 张 | 阈值 {self._brisque_threshold:.0f}")

    def _append_capture_log(
        self, path: Path, score: float, passed: bool, elapsed: float,
        *, threshold: float | None = None, ffc_enabled: bool | None = None,
    ) -> None:
        """追加到 logs/capture_log.csv。首次写入加表头。"""
        try:
            _LOG_DIR.mkdir(parents=True, exist_ok=True)
            new_file = not _CAPTURE_LOG.exists()
            with _CAPTURE_LOG.open("a", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new_file:
                    w.writerow([
                        "timestamp", "tab", "filename", "brisque",
                        "verdict", "threshold", "elapsed_s",
                        "ffc_enabled",
                    ])
                w.writerow([
                    datetime.now().isoformat(timespec="seconds"),
                    self.mode,
                    path.name,
                    f"{score:.3f}",
                    "合格" if passed else "不合格",
                    f"{self._brisque_threshold if threshold is None else threshold:.1f}",
                    f"{elapsed:.3f}",
                    str(self.correction.enabled if ffc_enabled is None else ffc_enabled),
                ])
        except Exception:
            log.exception("写 capture_log.csv 失败")

    def _get_current_frame_snapshot_for_snap(self) -> FrameSnapshot | None:
        """取得图像与同一帧信息；SDK 缓冲释放后返回值仍可安全使用。"""
        if self._stream is not None:
            return self._stream.latest_frame
        # 没在采集 → 临时取一帧
        try:
            self.camera.start_grabbing()
            result = self.camera.grab_frame_bgr(timeout_ms=2000)
            if result is None:
                return None
            bgr, raw = result
            try:
                frame_metadata = self.camera.copy_frame_metadata(raw)
                return FrameSnapshot(bgr=bgr.copy(), metadata=frame_metadata)
            finally:
                self.camera.free_frame(raw)
        except CameraError as e:
            self._err(str(e))
            return None
        finally:
            try:
                self.camera.stop_grabbing()
            except CameraError:
                pass

    def _get_current_frame_for_snap(self) -> np.ndarray | None:
        """兼容 FFC 参考采集：只返回图像，抓拍保存使用配对快照接口。"""
        snapshot = self._get_current_frame_snapshot_for_snap()
        return None if snapshot is None else snapshot.bgr

    def _create_capture_metadata(
        self,
        *,
        frame_snapshot: FrameSnapshot,
        prefix: str,
        workflow_active: bool,
        rep: int | None,
        side: str | None,
        path: Path,
        rotation_deg: int,
        ffc_applied: bool,
        output_width: int,
        output_height: int,
    ) -> CaptureMetadata:
        """在主线程快照所有 UI/相机状态，后台保存线程只读该不可变对象。"""
        device = self.camera.device

        def enabled_int(widget: QSpinBox) -> int | None:
            return int(widget.value()) if widget.isEnabled() else None

        def enabled_float(widget: QDoubleSpinBox) -> float | None:
            return float(widget.value()) if widget.isEnabled() else None

        ext = path.suffix.lower()
        wb_mode = self.cb_wb.currentData()
        exposure_readback = self._metadata_float_cache["ExposureTime"]
        gain_readback = self._metadata_float_cache["Gain"]
        # 自动曝光/增益可在两次 UI 参数刷新之间变化；优先使用
        # SDK 随帧水印中的实际值，仍然不需要在抓拍热路径访问相机。
        if (
            self._metadata_enum_cache["ExposureAuto"] not in (None, 0)
            and frame_snapshot.metadata.exposure_time_us is not None
        ):
            exposure_readback = frame_snapshot.metadata.exposure_time_us
        if (
            self._metadata_enum_cache["GainAuto"] not in (None, 0)
            and frame_snapshot.metadata.gain is not None
        ):
            gain_readback = frame_snapshot.metadata.gain
        return CaptureMetadata(
            capture_id=CaptureMetadata.new_capture_id(),
            captured_at=frame_snapshot.metadata.received_at,
            accession_no=self.capture_info.accession_no,
            prefix_source=self._prefix_source,
            field_tag_code=self._active_field_tag_code,
            planting=self._planting_snapshot(),
            filename_prefix=prefix,
            mode=self.mode,
            workflow_active=workflow_active,
            rep=rep,
            side=side,
            filename=path.name,
            image_variant="processed",
            device_manufacturer=(device.manufacturer or None) if device else None,
            device_model=(device.model or None) if device else None,
            device_serial=(device.serial or None) if device else None,
            device_transport=(device.transport or None) if device else None,
            device_ip=(device.ip or None) if device else None,
            frame=frame_snapshot.metadata,
            exposure_readback_us=exposure_readback,
            gain_readback=gain_readback,
            exposure_auto_code=self._metadata_enum_cache["ExposureAuto"],
            gain_auto_code=self._metadata_enum_cache["GainAuto"],
            trigger_mode_code=self._metadata_enum_cache["TriggerMode"],
            white_balance_mode=str(wb_mode) if wb_mode is not None else None,
            white_balance_red=int(self.sp_wb_r.value()),
            white_balance_green=int(self.sp_wb_g.value()),
            white_balance_blue=int(self.sp_wb_b.value()),
            brightness=enabled_int(self.sp_brightness),
            gamma=enabled_float(self.sp_gamma),
            saturation=enabled_int(self.sp_saturation),
            contrast=enabled_int(self.sp_contrast),
            sharpness=enabled_int(self.sp_sharpness),
            output_format=ext.lstrip(".").upper(),
            jpeg_quality=92 if ext in (".jpg", ".jpeg") else None,
            png_compression=1 if ext == ".png" else None,
            tiff_compression="none" if ext in (".tif", ".tiff") else None,
            rotation_deg=rotation_deg,
            ffc_applied=ffc_applied,
            ffc_has_flat=self.correction.has_flat,
            ffc_has_dark=self.correction.has_dark,
            ffc_calibration_id=self.correction.reference_id,
            output_width=output_width,
            output_height=output_height,
        )

    def _planting_snapshot(self):
        snapshot = self.capture_info.snapshot()
        if self._device:
            snapshot["authorized_device_id"] = self._device.device_id
            snapshot["attribution"] = "self_reported"
        if self._offline and not self.custom_mode:
            snapshot["offline_exported_at"] = self._tag_db.exported_at.isoformat()
        return snapshot

    def _register_progress_key(self):
        if self.reporter and not self._offline and not self._device:
            self.reporter.register_key(self.le_bearer_key.text())

    def _retry_progress_sync(self):
        if self.reporter:
            self._register_progress_key()
            try:
                self.reporter.retry()
            except Exception:
                self.lbl_sync.setText('无法写入统计队列，请检查磁盘空间与目录权限')

    def _refresh_source_options(self, *_):
        if not self.reporter:
            return
        current = self.cb_planting_location.currentText()
        options = sorted({x['location'] for x in self.reporter.contexts
                          if x.get('year') == self.sp_planting_year.value()
                          and isinstance(x.get('location'), str)})
        self.cb_planting_location.clear()
        self.cb_planting_location.addItems(options)
        self.cb_planting_location.setEditText(current)

    def _refresh_sync_status(self):
        if self.classic:
            return classic_view.refresh_sync_status(self)
        local_failure = bool(self.reporter and self.reporter.failed_local)
        self.btn_sync_retry.setVisible(bool(self._device or not self._offline or local_failure))
        local_only = self._offline and not self._device
        self.btn_sync_retry.setText("重试写入队列" if local_only else "补传记录")
        self.btn_sync_retry.setToolTip("把统计记录重新写入本机队列" if local_only
                                       else "重试补传拍照统计记录，不会重新保存照片。")
        self.btn_sync_retry.setAccessibleName(self.btn_sync_retry.text())
        if not self.reporter:
            return
        try:
            count, rejected = self.reporter.outbox.summary()
            if self._device:
                error = self.reporter.device_error or self.reporter.error or rejected
                if local_failure:
                    error = "本地统计队列写入失败，照片已保存，请检查磁盘后重试"
                if self.reporter.outbox.legacy_waiting():
                    error = (error + "\n" if error else "") + "旧版个人记录请在「设备授权」中补传"
                source = "本地查码" if self._offline else "联网查码"
                self.sync_section.setVisible(bool(count or error))
                message = f"统计记录待同步 {count} 条" if count else ""
                self.lbl_sync.setText("\n".join(filter(None, (message, error))))
                self.lbl_sync.setToolTip(f"{source}，联网后自动补传。最近同步 {self.reporter.last_success or '—'}")
                return
            if self._offline:
                self.sync_section.setVisible(bool(count or local_failure or rejected))
                message = f"统计记录待同步 {count} 条（离线）"
                if local_failure:
                    message += "\n照片已保存，队列写入失败，请检查磁盘并重试"
                elif rejected:
                    message += f"\n{rejected}"
                self.lbl_sync.setText(message)
                self.lbl_sync.setToolTip("切回联网查询，输入拍摄人本人的密钥即可补传。")
                return
            error = self.reporter.error or rejected
            self.sync_section.setVisible(bool(count or error or local_failure))
            self.lbl_sync.setText(f"统计记录待同步 {count} 条"
                                  + (f"\n{error}" if error else ''))
            self.lbl_sync.setToolTip(f"最近同步 {self.reporter.last_success or '—'}")
            if self.reporter.contexts != self._last_context_options:
                self._last_context_options = list(self.reporter.contexts)
                self._refresh_source_options()
        except Exception:
            self.sync_section.show()
            self.lbl_sync.setText('无法读取统计队列，请检查磁盘。照片保存独立运行。')

    def _prepare_reporting_context(self):
        info = self._qr_info
        if info is None or info.code != self._active_field_tag_code:
            raise StorageError('请先扫码或输入挂牌号，确认田间行')
        if info.is_ck:
            raise StorageError('CK 不需要采集照片。')
        root = self._save_root or self._save_dir
        if root is None:
            raise StorageError('请先选择保存目录')
        storage = prepare_row_storage(root, info=info, mode=self.mode,
                                      extension=self.cb_format.currentText())
        self._use_storage(storage)
        self._make_reporting_context(info)

    def _use_storage(self, storage):
        self._row_storage = storage
        self._save_root = self._save_root or self._save_dir
        self._save_dir = storage.folder
        self._display_format(storage.extension.upper())
        self.lbl_save_dir.setText(str(storage.folder))
        self.lbl_save_dir.setToolTip(str(storage.folder))
        if storage.notice:
            self.view.show_warning(storage.notice, 10000)

    def _make_reporting_context(self, info):
        person = {}
        if self.reporter:
            if self._device:
                try:
                    person = self.reporter.device_snapshot(info.photographer)
                except DeviceError as exc:
                    raise StorageError(str(exc)) from None
            elif self._offline:
                person = self.reporter.offline_snapshot(info.photographer["id"])
            else:
                person = self.reporter.snapshot(self.le_bearer_key.text())
        self._report_context = {**person, **info.identity_payload(),
                                'year': info.year, 'location': info.location, 'is_ck': False}
        if self.reporter:
            try:
                self.reporter.outbox.set('scope_' + self.mode, {'year': info.year, 'location': info.location})
            except sqlite3.Error:
                raise StorageError('无法写入本地统计队列，请检查磁盘空间和目录权限。') from None

    def _display_format(self, name):
        """旧材料沿用首次拍摄的格式，不能因此改变新材料的格式偏好。"""
        self._setting_format = True
        try:
            self.cb_format.setCurrentText(name)
        finally:
            self._setting_format = False

    def _format_changed(self):
        if not self._setting_format:
            self._preferred_format = self.cb_format.currentText()
            if self.auto.enabled and not self.tag_locked():
                self.auto.invalidate()
            self._sync_gallery_context()

    def choose_save_dir(self) -> None:
        if self.tag_locked():
            return
        if self.auto.enabled:
            self.auto.invalidate()
        self._prompt_save_dir()
        if self.auto.enabled:
            self.auto.invalidate()
        self.view.setFocus()

    def _prompt_save_dir(self) -> bool:
        start = str(self._save_root or self._save_dir or '')
        title = ("选择保存根目录（自动创建「自定义材料」和群体子目录）" if self.custom_mode
                 else "选择种植表保存根目录（自动创建群体子目录）")
        d = QFileDialog.getExistingDirectory(self, title, start)
        if not d:
            return False
        self._save_root = Path(d)
        self._save_dir = self._save_root
        self._report_context = None
        self._sync_gallery_context()
        self.lbl_save_dir.setText(str(self._save_dir))
        self._picked_directory = True
        if self.classic:
            self.lbl_save_dir.setStyleSheet("color: #d8d8d8;")
        self.lbl_save_dir.setToolTip(str(self._save_dir))
        if self.spike_panel is not None:
            self.spike_panel.request_refresh()
        return True

    # ============================== 参数 ==============================

    def _on_rotation_changed(self, _idx: int) -> None:
        self._rotation_deg = int(self.cb_rotate.currentData() or 0)
        if hasattr(self, "auto") and self.auto.enabled:
            self.auto.invalidate()

    def _apply_rotation(self, bgr: np.ndarray) -> np.ndarray:
        return self._rotate_static(bgr, self._rotation_deg)

    @staticmethod
    def _rotate_static(bgr: np.ndarray, deg: int) -> np.ndarray:
        """无状态版,方便从工作线程调用(避免读 self._rotation_deg 的竞态)。"""
        if deg == 0:
            return bgr
        if deg == 90:
            return cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
        if deg == 180:
            return cv2.rotate(bgr, cv2.ROTATE_180)
        if deg == 270:
            return cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
        return bgr

    def _unlock_image_quality_params(self) -> None:
        """把图像质量参数的 Enable 节点全部打开。海康相机默认 Gamma/Saturation 等
        是 disabled,Bool 节点没打开时对应的值节点不可访问。
        Gamma 还需要把 GammaSelector 设为 'User',才能用我们写入的值。
        每个开关都 best-effort,失败不报错(相机可能不支持就跳过)。"""
        if not self.camera.is_connected():
            return
        enable_keys = (
            "GammaEnable", "BrightnessEnable", "SaturationEnable",
            "ContrastEnable", "SharpnessEnable", "HueEnable",
            "BlackLevelEnable", "ColorTransformationEnable",
            # 一些海康相机用 ColorCorrection 这个统一开关
            "ColorCorrectionEnable", "LUTEnable",
        )
        ok, fail = [], []
        for k in enable_keys:
            try:
                self.camera.set_bool(k, True)
                ok.append(k)
            except CameraError as e:
                fail.append(f"{k}({e.code:#x})")
        log.info("unlock 成功: %s", ok)
        log.info("unlock 失败/不支持: %s", fail)
        # Gamma 默认是 sRGB(只读曲线),改成 User 才能写自定义值
        try:
            self.camera.set_enum_string("GammaSelector", "User")
            log.info("GammaSelector=User OK")
        except CameraError as e:
            log.info("GammaSelector=User 失败: %s", e)

    def reload_params_from_camera(self) -> None:
        if not self.camera.is_connected():
            return
        self._loading_params = True
        try:
            # 注:Gamma/Saturation/Contrast/Sharpness 在 BayerBG8 像素格式下相机 ISP 关闭,
            # 这些节点访问会返回 0x80000106。不再尝试解锁,失败 → SpinBox 自动 disabled。
            # 项目走"色卡校正"路线,这些参数不动,保留 disabled 即可。
            self._load_float("ExposureTime", self.sp_exposure)
            self._load_float("Gain", self.sp_gain)
            self._load_int("Brightness", self.sp_brightness)
            self._load_float("Gamma", self.sp_gamma)
            self._load_int("Saturation", self.sp_saturation)
            self._load_int("Contrast", self.sp_contrast)
            self._load_int("Sharpness", self.sp_sharpness)

            # 白平衡当前模式 — 用数值映射回字符串
            wb = self.camera.get_enum("BalanceWhiteAuto")
            wb_str = {0: "Off", 1: "Once", 2: "Continuous"}.get(wb if wb is not None else 0, "Off")
            idx = self.cb_wb.findData(wb_str)
            self.cb_wb.setCurrentIndex(idx if idx >= 0 else 0)

            # R/G/B 增益(BalanceRatioSelector + BalanceRatio)
            self._reload_balance_ratios()

            fps = self.camera.get_float("ResultingFrameRate")
            self.lbl_fps.setText(f"{fps[0]:.1f}" if fps else "-")
            self.lbl_pixel.setText(self.camera.pixel_format_name())
            self._refresh_metadata_enum_cache()
        finally:
            self._loading_params = False

    def _refresh_metadata_enum_cache(self) -> None:
        """参数刷新/连接时一次性回读元数据所需的枚举节点。"""
        if not self.camera.is_connected():
            return
        for key in self._metadata_enum_cache:
            self._metadata_enum_cache[key] = self.camera.get_enum(key)

    def _clear_metadata_camera_cache(self) -> None:
        for key in self._metadata_float_cache:
            self._metadata_float_cache[key] = None
        for key in self._metadata_enum_cache:
            self._metadata_enum_cache[key] = None

    # Red=0, Green=1, Blue=2 — 海康 BalanceRatioSelector 枚举常量
    _WB_CHANNEL_IDX = {"Red": 0, "Green": 1, "Blue": 2}

    def _select_wb_channel(self, channel: str) -> bool:
        """选 R/G/B 通道。优先用数值枚举(更稳),fallback 到字符串。"""
        if not self.camera.is_connected():
            return False
        idx = self._WB_CHANNEL_IDX.get(channel)
        if idx is None:
            return False
        try:
            self.camera.set_enum("BalanceRatioSelector", idx)
            return True
        except CameraError as e1:
            log.debug("BalanceRatioSelector=%d num failed: %s,试字符串", idx, e1)
        try:
            self.camera.set_enum_string("BalanceRatioSelector", channel)
            return True
        except CameraError as e2:
            log.warning("BalanceRatioSelector=%s string also failed: %s", channel, e2)
            return False

    def _reload_balance_ratios(self) -> None:
        """从相机读 R/G/B BalanceRatio(整数节点)回填三个 SpinBox。"""
        mapping = (("Red", self.sp_wb_r), ("Green", self.sp_wb_g), ("Blue", self.sp_wb_b))
        for channel, spin in mapping:
            if not self._select_wb_channel(channel):
                spin.setEnabled(False)
                continue
            v = self.camera.get_int("BalanceRatio")
            if v is None:
                spin.setEnabled(False)
                continue
            cur, lo, hi = v
            spin.setEnabled(True)
            spin.blockSignals(True)
            spin.setRange(int(lo), int(hi))
            spin.setValue(int(cur))
            spin.blockSignals(False)

    def _load_float(self, key: str, spin: QDoubleSpinBox) -> None:
        v = self.camera.get_float(key)
        if v is None:
            spin.setEnabled(False)
            if key in self._metadata_float_cache:
                self._metadata_float_cache[key] = None
            return
        cur, lo, hi = v
        if key in self._metadata_float_cache:
            self._metadata_float_cache[key] = float(cur)
        spin.setEnabled(True)
        spin.blockSignals(True)
        spin.setRange(lo, hi)
        spin.setValue(cur)
        spin.blockSignals(False)

    def _load_int(self, key: str, spin: QSpinBox) -> None:
        v = self.camera.get_int(key)
        if v is None:
            spin.setEnabled(False)
            return
        cur, lo, hi = v
        spin.setEnabled(True)
        spin.blockSignals(True)
        spin.setRange(int(lo), int(hi))
        spin.setValue(int(cur))
        spin.blockSignals(False)

    def _safe_set_float(self, key: str, value: float) -> None:
        if self._loading_params or not self.camera.is_connected():
            return
        try:
            self.camera.set_float(key, value)
            if key in self._metadata_float_cache:
                readback = self.camera.get_float(key)
                self._metadata_float_cache[key] = (
                    float(readback[0]) if readback is not None else float(value)
                )
        except CameraError as e:
            log.warning("set %s=%s failed: %s", key, value, e)

    def _safe_set_int(self, key: str, value: int) -> None:
        if self._loading_params or not self.camera.is_connected():
            return
        try:
            self.camera.set_int(key, value)
        except CameraError as e:
            log.warning("set %s=%s failed: %s", key, value, e)

    def _safe_set_enum(self, key: str, value) -> None:
        if self._loading_params or value is None or not self.camera.is_connected():
            return
        try:
            self.camera.set_enum(key, int(value))
            if key in self._metadata_enum_cache:
                readback = self.camera.get_enum(key)
                self._metadata_enum_cache[key] = (
                    int(readback) if readback is not None else int(value)
                )
        except CameraError as e:
            log.warning("set enum %s=%s failed: %s", key, value, e)

    def _safe_set_enum_string(self, key: str, value) -> None:
        if self._loading_params or not value or not self.camera.is_connected():
            return
        try:
            self.camera.set_enum_string(key, str(value))
            if key in self._metadata_enum_cache:
                # 字符串枚举的数值由相机型号决定，只在参数修改时
                # 回读一次，不把 SDK 访问留在每张抓拍的热路径。
                self._metadata_enum_cache[key] = self.camera.get_enum(key)
        except CameraError as e:
            log.warning("set enum-str %s=%s failed: %s", key, value, e)

    def _set_balance_ratio(self, channel: str, value: int) -> None:
        """手动 R/G/B 增益调整 — 先选通道(数值枚举),再写整数值。"""
        if self._loading_params or not self.camera.is_connected():
            return
        if not self._select_wb_channel(channel):
            return
        try:
            self.camera.set_int("BalanceRatio", int(value))
        except CameraError as e:
            log.warning("set BalanceRatio[%s]=%s failed: %s", channel, value, e)

    def _trigger_wb_once(self) -> None:
        """触发一次自动白平衡 — 相机会基于当前画面校准,然后自动切回 Off。"""
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        if self._stream is None:
            QMessageBox.information(
                self, "提示",
                "请先点'连续采集'让相机有画面输入,再执行一键白平衡。"
            )
            return
        try:
            self.camera.set_enum_string("BalanceWhiteAuto", "Once")
        except CameraError as e:
            self._err(str(e))
            return
        self._status("一键白平衡已触发,2 秒后回读结果", side=False)
        # 等相机算完,把状态回填到 UI
        QTimer.singleShot(2000, self._after_wb_once)

    def _after_wb_once(self) -> None:
        """Once 计算完后:显式 Off 锁住 → 读 R/G/B → 重写值 → 存用户预设。"""
        if not self.camera.is_connected():
            return

        # 1) 先显式把 BalanceWhiteAuto 切回 Off 锁住自动模式
        #    某些相机不会自动从 Once 退回,导致 selector 锁死无法读 R/G/B
        try:
            self.camera.set_enum_string("BalanceWhiteAuto", "Off")
        except CameraError as e:
            log.warning("强制 BalanceWhiteAuto=Off 失败: %s", e)

        # 2) 读出相机算好的 R/G/B(整数节点)
        rgb: dict[str, int] = {}
        for ch in ("Red", "Green", "Blue"):
            if not self._select_wb_channel(ch):
                log.warning("read BalanceRatio[%s] selector failed", ch)
                continue
            v = self.camera.get_int("BalanceRatio")
            if v is not None:
                rgb[ch] = int(v[0])
        if len(rgb) != 3:
            self._err("读取 R/G/B 增益失败,无法保存为用户白平衡")
            return

        # 3) 重写一遍锁住(防御性)
        for ch, val in rgb.items():
            if not self._select_wb_channel(ch):
                continue
            try:
                self.camera.set_int("BalanceRatio", val)
            except CameraError as e:
                log.warning("回写 BalanceRatio[%s]=%d 失败: %s", ch, val, e)

        # 4) 存用户预设
        try:
            wb_config.save_user_wb(wb_config.WBParams(
                red=rgb["Red"], green=rgb["Green"], blue=rgb["Blue"],
            ))
        except Exception:
            log.exception("保存用户白平衡失败")

        # 5) 刷新 UI
        self._loading_params = True
        try:
            self._reload_balance_ratios()
            idx = self.cb_wb.findData("Off")
            self.cb_wb.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._loading_params = False
        self._refresh_wb_preset_label()
        self._status(
            f"白平衡完成并保存: R={rgb['Red']} G={rgb['Green']} B={rgb['Blue']}",
            side=False,
        )

    def _restore_factory_wb(self) -> None:
        """删用户预设 → 写出厂值到相机 → 刷新 UI。"""
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        ok = QMessageBox.question(
            self, "恢复出厂白平衡",
            "确定要丢弃当前用户白平衡,恢复软件出厂默认?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ok != QMessageBox.StandardButton.Yes:
            return
        wb_config.delete_user_wb()
        self._apply_wb_to_camera(wb_config.factory_wb())
        self._refresh_wb_preset_label()
        self._status("已恢复出厂白平衡", side=False)

    def _apply_wb_to_camera(self, wb: "wb_config.WBParams") -> None:
        """把一组 R/G/B 写入相机(强制 Off + 三通道分别写)。"""
        if not self.camera.is_connected():
            return
        # 强制手动模式
        try:
            self.camera.set_enum_string("BalanceWhiteAuto", "Off")
        except CameraError as e:
            log.warning("BalanceWhiteAuto=Off failed: %s", e)
        # 写三通道(整数节点)
        for ch, val in wb.as_camera_dict().items():
            if not self._select_wb_channel(ch):
                log.warning("apply WB: select %s failed", ch)
                continue
            try:
                self.camera.set_int("BalanceRatio", int(val))
            except CameraError as e:
                log.warning("apply WB[%s]=%d failed: %s", ch, val, e)
        # 写完回读 UI
        self._loading_params = True
        try:
            self._reload_balance_ratios()
            idx = self.cb_wb.findData("Off")
            self.cb_wb.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._loading_params = False

    def _refresh_wb_preset_label(self) -> None:
        wb, source = wb_config.active_wb()
        if source == "user":
            self.lbl_wb_preset.setText(
                f"白平衡来源: 用户保存 | {wb}"
            )
            if self.classic:
                self.lbl_wb_preset.setStyleSheet("color: #f29429; font-size: 11px;")
            else:
                themed(self.lbl_wb_preset, f"color: {ACCENT}; font-size: 12px;")
        else:
            self.lbl_wb_preset.setText(
                f"白平衡来源: 出厂默认 | {wb}"
            )
            if self.classic:
                self.lbl_wb_preset.setStyleSheet("color: #aaa; font-size: 11px;")
            else:
                themed(self.lbl_wb_preset, f"color: {MUTED}; font-size: 12px;")

    def _clear_input_focus(self) -> None:
        """把当前输入控件的焦点收回,触发 editingFinished;按 Esc 或抓拍前调用。"""
        focused = QApplication.focusWidget()
        if isinstance(focused, (QLineEdit, QAbstractSpinBox)):
            focused.clearFocus()
            self.view.setFocus()

    # ============================== 通用 ==============================

    def _update_button_states(self, *, streaming: Optional[bool] = None) -> None:
        connected = self.camera.is_connected()
        if streaming is None:
            streaming = self._stream is not None
        self.btn_connect.setEnabled(not connected)
        self.btn_disconnect.setEnabled(connected)
        self.btn_stream.setEnabled(connected)
        if not self.classic:
            live = connected and streaming
            text = "实时预览" if live else "预览暂停" if connected else "未连接相机"
            model = getattr(self._connected_info, "model", "") if connected else ""
            self.live_status.setText(text)
            self.live_status.setToolTip(f"相机型号  {model}" if model else text)
            self.live_status.setAccessibleDescription(model or text)
            set_symbol(self.btn_stream, "stop" if live else "play", MUTED, 15)
            self.btn_stream.setAccessibleName("停止采集" if live else "连续采集")
            set_symbol(self.live_mark, "live", ACCENT if live else MUTED, 17, 1.0)
            self.view.set_camera_ready(connected, streaming)
        self.btn_single.setEnabled(connected)
        self.btn_snap.setEnabled(connected and not self._snap_in_flight
                                 and not self._closing and self.pipeline.can_accept() and self.auto.allowed()
                                 and self.spike_panel.workflow.current_step() is not None)
        self.btn_reload_params.setEnabled(connected)

    def _status(self, msg: str, *, side: bool = False) -> None:
        win = self.window()
        bar = getattr(win, "statusBar", None)
        if bar is None:
            return
        bar = bar()
        if side:
            # 右下角 - 用 permanent widget
            setter = getattr(win, "set_right_status", None)
            if setter is not None:
                setter(msg)
                return
        bar.showMessage(msg)

    def _err(self, msg: str) -> None:
        QMessageBox.warning(self, "错误", msg)

    # ============================== 平场校正 (FFC) ==============================

    def _ffc_persist_path(self) -> Path:
        return _CALIB_DIR / f"flat_field_{self.mode}.npz"

    def _try_load_persisted_ffc(self) -> None:
        path = self._ffc_persist_path()
        if not path.exists():
            return
        try:
            self.correction.load(path)
            log.info("[%s] FFC 自动加载: %s", self.mode, path)
        except Exception:
            log.exception("FFC 加载失败 %s", path)

    def _refresh_ffc_status(self) -> None:
        has_flat = self.correction.has_flat
        has_dark = self.correction.has_dark

        if not has_flat:
            # 没亮场就没法校正,无论有没有暗场
            if has_dark:
                self.lbl_ffc_status.setText("校正状态: 仅有暗场,缺亮场 — 请采集亮场")
            else:
                self.lbl_ffc_status.setText("校正状态: 未采集参考")
            if self.classic:
                self.lbl_ffc_status.setStyleSheet("color: #888; font-size: 11px;")
            else:
                themed(self.lbl_ffc_status, f"color: {MUTED}; font-size: 12px;")
            self.cb_ffc_enable.setEnabled(False)
            self.cb_ffc_enable.blockSignals(True)
            self.cb_ffc_enable.setChecked(False)
            self.cb_ffc_enable.blockSignals(False)
            self.btn_clear_flat.setEnabled(has_dark)  # 有暗场也允许清
            return

        self.cb_ffc_enable.setEnabled(True)
        self.btn_clear_flat.setEnabled(True)
        self.cb_ffc_enable.blockSignals(True)
        self.cb_ffc_enable.setChecked(self.correction.enabled)
        self.cb_ffc_enable.blockSignals(False)

        m = self.correction.flat_mean       # mean(F - D)
        d = self.correction.dark_mean       # mean(D), 可能为 None
        shape = self.correction.reference_shape
        state = '启用' if self.correction.enabled else '禁用'
        dark_tag = (
            f"D={d[0]:.0f}/{d[1]:.0f}/{d[2]:.0f}" if d is not None else "D=无"
        )
        if m is not None and shape is not None:
            txt = (
                f"校正状态: {state} | {shape[1]}×{shape[0]} | "
                f"信号(F-D) B={m[0]:.0f} G={m[1]:.0f} R={m[2]:.0f} | {dark_tag}"
            )
        else:
            txt = f"校正状态: {state} | {dark_tag}"
        color = ACCENT if self.correction.enabled else MUTED
        self.lbl_ffc_status.setText(txt)
        if self.classic:
            color = "#f29429" if self.correction.enabled else "#888"
            self.lbl_ffc_status.setStyleSheet(f"color: {color}; font-size: 11px;")
        else:
            themed(self.lbl_ffc_status, f"color: {color}; font-size: 12px;")

    def _capture_dark_field(self) -> None:
        """采集暗场(盖镜头)。会立刻持久化(如果同时有亮场)。"""
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        bgr = self._get_current_frame_for_snap()
        if bgr is None:
            self._err("没有可用画面 — 先点连续采集或单次采集")
            return
        try:
            summary = self.correction.set_dark(bgr)
        except Exception as e:
            self._err(f"采集暗场失败: {e}")
            return

        mean = summary["mean"]   # BGR
        chan_max = summary["max"]
        notes = []
        if float(np.mean(mean)) > 20:
            notes.append("暗场均值 > 20,可能没盖好镜头或环境漏光")
        if (chan_max >= 50).any():
            notes.append("有像素 > 50,确认镜头盖严实")

        # 只有同时存在亮场时才落盘(npz 至少要 flat 字段)
        if self.correction.has_flat:
            try:
                self.correction.save(self._ffc_persist_path())
            except Exception:
                log.exception("FFC 保存失败(暗场更新后)")

        self._refresh_ffc_status()
        msg = (
            f"暗场已采集\n"
            f"分辨率: {summary['shape'][1]}×{summary['shape'][0]}\n"
            f"BGR 均值: {mean.round(2).tolist()}  (越低越好)\n"
            f"BGR 最大值: {chan_max.tolist()}\n"
        )
        if not self.correction.has_flat:
            msg += "\n下一步:盖好白板再点「采集亮场」"
        if notes:
            msg += "\n\n" + "\n".join(notes)
        QMessageBox.information(self, "暗场", msg)

    def _capture_flat_field(self) -> None:
        if not self.camera.is_connected():
            self._err("请先连接相机")
            return
        bgr = self._get_current_frame_for_snap()
        if bgr is None:
            self._err("没有可用画面 — 先点连续采集或单次采集")
            return
        try:
            summary = self.correction.set_flat(bgr)
        except Exception as e:
            self._err(f"采集亮场失败: {e}")
            return

        # summary["mean"] = mean(F-D),原始亮场亮度看 raw_mean
        signal_mean = summary["mean"]
        raw_mean = summary.get("raw_mean", signal_mean)
        chan_max = summary["max"]
        avg = float(np.mean(raw_mean))
        notes = []
        if avg < 80:
            notes.append("整体偏暗,建议加大曝光重新采集")
        elif avg > 235:
            notes.append("接近饱和,角落像素可能被裁掉,建议降低曝光重新采集")
        if (chan_max >= 254).any():
            notes.append("部分像素已饱和(=255),校正在这些位置不可靠")
        if not self.correction.has_dark:
            notes.append("ℹ️ 未采暗场,当前按 D=0 计算 — 短曝光下影响可忽略")

        try:
            self.correction.save(self._ffc_persist_path())
        except Exception:
            log.exception("FFC 保存失败")

        self._refresh_ffc_status()
        msg = (
            f"亮场参考已采集\n"
            f"分辨率: {summary['shape'][1]}×{summary['shape'][0]}\n"
            f"原始 BGR 均值: {raw_mean.round(1).tolist()}\n"
            f"信号(F-D) BGR 均值: {signal_mean.round(1).tolist()}\n"
            f"BGR 最暗角: {summary['min'].tolist()}\n"
            f"BGR 最亮处: {chan_max.tolist()}"
        )
        if notes:
            msg += "\n\n" + "\n".join(notes)
        QMessageBox.information(self, "亮场", msg)

    def _clear_flat_field(self) -> None:
        self.correction.clear()
        try:
            p = self._ffc_persist_path()
            if p.exists():
                p.unlink()
        except Exception:
            log.exception("删除 FFC 文件失败")
        self._refresh_ffc_status()
        self._status("已清除平场参考", side=False)

    def _on_ffc_toggled(self, on: bool) -> None:
        self.correction.set_enabled(on)
        self._refresh_ffc_status()

    # ============================== 麦穗工作流 ==============================

    def _on_workflow_start_requested(self) -> None:
        if self.spike_panel is None or self.spike_panel.workflow.active or self._qr_request_pending:
            return
        if self._prefix_source == "manual":
            self._start_from_manual_tag()
        elif self.custom_mode:
            self._start_custom_material()

    def _source_problem(self):
        if self._device:
            try:
                self._device.check()
            except DeviceError as exc:
                return str(exc)
            if self._offline and not self._tag_db:
                return self._tag_db_error or "请先选择本地挂牌库"
            if not self._person or (self.capture_info and self.capture_info.photographer != self._person):
                return "请在右上角输入完整姓名并登记拍摄人"
        elif self.custom_mode:
            return "请先确认设备授权并登记拍摄人"
        elif self._offline:
            if self._tag_db is None:
                return self._tag_db_error or "请先选择离线挂牌库"
            if self._offline_photographer_id is None:
                return "请在右上角选择自己的拍摄账号"
        else:
            bearer = self.le_bearer_key.text()
            if not bearer:
                return "请先输入 Bearer 密钥"
            if not bearer.isascii() or bearer != bearer.strip() or any(ord(c) < 33 or ord(c) == 127 for c in bearer):
                return "Bearer 密钥格式无效"
        if self._offline:
            try:
                self._tag_db.check_current()
            except FieldTagError as exc:
                return str(exc)
        return ""

    def _check_tag_source(self):
        problem = self._source_problem()
        if problem:
            self.view.show_warning(problem, 6000)
        return not problem

    def _clear_tag_identity(self):
        if not self.classic:
            self.view.clear_retry_warning()
        if self._row_storage is not None:
            self._display_format(self._preferred_format)
        self._active_field_tag_code = None
        self._qr_info = None
        self._custom_info = None
        self._row_storage = None
        self._report_context = None
        self._draw_empty_identity()

    def _draw_empty_identity(self):
        if self.custom_mode:
            message = ("请先在右上角登记拍摄人。" if not self._person
                       else "仅保存在本机，不计入网站统计。回车开始。")
            self.lbl_planting_info.setText(message)
            if not self.classic:
                self.material_info.set_details()
                self.material_row.hide()
                self.material_name.hide()
                self.material_area.show()
            return
        if self.classic:
            return classic_view.clear_identity(self)
        if self._device:
            if self._offline and not self._tag_db:
                message = self._tag_db_error or "请选择本地挂牌库。"
            elif not self._person:
                message = "请在右上角核对授权，输入姓名并登记。"
            else:
                message = ""  # 已登记，操作提示由扫码或手输区显示。
        elif not self._offline:
            message = "请扫码或输入挂牌号，联网确认田间行后开始。"
        elif not self._tag_db:
            message = self._tag_db_error or "请先选择离线挂牌库。"
        elif not self._offline_photographer_id:
            message = "请在右上角选择自己的拍摄账号，联网补传时需使用该账号密钥。"
        else:
            message = ""
        self.material_info.set_details()
        self.material_row.hide()
        self.material_name.hide()
        self.lbl_planting_info.setText(message)
        self.material_area.setVisible(bool(message))

    def _start_custom_material(self, *, reopening=None):
        """独立的本机采集入口。不会从查码失败回退到此处。"""
        if (not self.custom_mode or self.tag_locked() or self._closing or self._shutting_down
                or not self._check_tag_source()):
            return
        try:
            person = self._person
            info = CustomMaterial(self.le_population.text(), self.le_prefix.text(),
                                  person["id"], person["display_name"])
            if self._save_dir is None and not self._prompt_save_dir():
                return
            # 文件对话框会运行嵌套事件循环，返回后重新核对登记人和设备。
            if (not self.custom_mode or self.tag_locked() or self._closing or self._shutting_down
                    or not self._check_tag_source() or self._person != info.photographer):
                return
            storage = prepare_row_storage(self._save_root or self._save_dir, info=info,
                                          mode=self.mode, extension=self.cb_format.currentText())
            if reopening and (info != reopening[0] or storage.photo_path(*reopening[1]) != reopening[2].path):
                raise StorageError("材料或保存位置已变化，请重新核对后再重拍。")
            existing = storage.existing(self.spike_panel.positions())
            self._clear_tag_identity()
            self._custom_info = info
            self.le_population.setText(info.population_name)
            self.le_prefix.setText(info.accession_no)
            self._use_storage(storage)
            self._draw_identity(info)
            if not self.spike_panel.start_with_prefix(storage.prefix, checked=True, existing=existing):
                self._clear_tag_identity()
                return
            self._status("", side=True)
            self._restore_capture_focus()
            self._refresh_capture_capacity()
            if reopening:
                self.auto.select_single(reopening[1], reopening[2])
        except (OSError, ValueError) as exc:
            self.view.show_warning(str(exc), 6500)

    def _start_from_manual_tag(self):
        if self._qr_request_pending or self._shutting_down:
            return
        self._clear_tag_identity()
        if not self._check_tag_source():
            return
        try:
            code = normalize_field_tag_code(self.le_prefix.text())
        except FieldTagError:
            self.view.show_warning("请输入挂牌编号，例如 PCJ1。没有挂牌请选「自定义材料」。", 5000)
            return
        self._qr_request_id += 1
        self._qr_request_code = code
        self._set_qr_request_pending(True)
        self._lookup_field_tag(self._qr_request_id, code)

    def _on_qr_detection_failed(self, request_id: int, message: str, *, retryable=False) -> None:
        if request_id != self._qr_request_id or not self._qr_request_pending or self._shutting_down:
            return
        self._set_qr_request_pending(False)
        if self.auto.enabled:
            self.auto.reject(self._qr_request_code, message, retryable=retryable)
        else:
            self._clear_tag_identity()
            self.view.show_warning(message, 5000)

    def _lookup_field_tag(self, request_id: int, code: str) -> None:
        if request_id != self._qr_request_id or not self._qr_request_pending or self._shutting_down:
            return
        device, person, db = self._device, self._person, self._tag_db
        offline, uid = self._offline, self._offline_photographer_id
        if not offline and not device:
            self._request_field_tag_api(request_id, code)
            return

        def lookup():
            try:
                if offline:
                    info = db.device_lookup(code, person) if device else db.lookup(code, uid)
                else:
                    info = parse_field_tag_data(device.tag(code, person))
            except (DeviceError, FieldTagError) as exc:
                if not self._shutting_down:
                    if isinstance(exc, DeviceError) and exc.reason in ("tag_transport", "tag_unavailable"):
                        self._tag_transport_failed.emit(request_id, str(exc), exc.reason == "tag_transport")
                    else:
                        self._qr_detection_failed.emit(request_id, str(exc))
            except Exception:
                if not self._shutting_down:
                    self._qr_detection_failed.emit(request_id, "查码失败，请检查本地库、网络和授权")
            else:
                if not self._shutting_down:
                    self._device_tag_done.emit(request_id, info)

        if offline and not self.auto.enabled:
            lookup()  # 沿用手输模式同步读本地库的行为
        else:
            self._qr_timeout_request_id = request_id
            self._qr_timeout_timer.start(10_000)
            self._lookup_futures.append(self._lookup_pool.submit(lookup))
            if not offline and self.auto.enabled and not self.auto.retrying:
                # 两次只读查码共享原有 10 秒期限。每次都由设备重新签名。
                self._tag_retry = lookup
                self._tag_retry_timer.start(4000)

    def _retry_current_tag(self):
        lookup = self._tag_retry
        if lookup is None or self._qr_timeout_request_id != self._qr_request_id:
            return
        self._tag_retry = None
        self._tag_retry_timer.stop()
        if self._shutting_down or self.auto.scanner.stable != self._qr_request_code:
            self._invalidate_qr_request()
            return
        log.warning("[%s] 挂牌查询未响应，补查一次 request=%s", self.mode, self._qr_request_id)
        self._lookup_futures.append(self._lookup_pool.submit(lookup))

    def _on_tag_transport_failed(self, request_id, message, quick_retry):
        if request_id != self._qr_timeout_request_id or self._shutting_down:
            return
        self._tag_transport_errors += 1
        if quick_retry and self._tag_retry is not None:
            self._retry_current_tag()
        elif self._tag_transport_errors >= len(self._lookup_futures):
            self._on_qr_detection_failed(request_id, message, retryable=True)

    def _request_field_tag_api(self, request_id: int, code: str) -> None:
        """发送固定端点请求；Bearer 不进入状态栏、异常文本或日志。"""
        if request_id != self._qr_request_id or not self._qr_request_pending:
            return
        bearer_bytes = self.le_bearer_key.text().encode("ascii")
        request = QNetworkRequest(QUrl(build_field_tag_api_url(code)))
        request.setRawHeader(b"Authorization", b"Bearer " + bearer_bytes)
        request.setRawHeader(b"Accept", b"application/json")
        request.setTransferTimeout(10_000)
        reply = self._network_manager.get(request)
        self._qr_reply = reply
        self._qr_timeout_request_id = request_id
        self._qr_timeout_timer.start(10_000)
        reply.finished.connect(
            lambda rid=request_id, current=reply:
            self._on_field_tag_reply_finished(rid, current)
        )

    def _on_field_tag_request_timeout(self) -> None:
        request_id = self._qr_timeout_request_id
        if (
            request_id is None
            or request_id != self._qr_request_id
            or not self._qr_request_pending
        ):
            return
        code = self._qr_request_code
        log.warning("[%s] 挂牌超时 request=%s offline=%s running=%d queued=%d",
                    self.mode, request_id, self._offline,
                    sum(f.running() for f in self._lookup_futures),
                    sum(not f.done() and not f.running() for f in self._lookup_futures))
        self._invalidate_qr_request()
        message = ("本地挂牌库读取超时，请检查磁盘和库文件。" if self._offline else
                   "挂牌服务请求超时（10 秒）。")
        if self.auto.enabled:
            self.auto.reject(code, message, retryable=not self._offline)
        else:
            self.view.show_warning(message, 5000)

    @staticmethod
    def _field_tag_http_error(status: int) -> str:
        messages = {
            401: "Bearer 密钥无效或已过期（401）",
            403: "当前 Bearer 密钥没有挂牌查询权限（403）",
            404: "未找到该挂牌编号（404）",
            429: "挂牌服务请求过于频繁，请稍后再试（429）",
        }
        return messages.get(status, f"挂牌服务返回错误（HTTP {status}）")

    @staticmethod
    def _field_tag_network_error(error: QNetworkReply.NetworkError) -> str:
        if error == QNetworkReply.NetworkError.TimeoutError:
            return "挂牌服务请求超时（10 秒）"
        if error == QNetworkReply.NetworkError.SslHandshakeFailedError:
            return "挂牌服务 TLS 安全连接失败"
        return "无法连接挂牌服务，请检查网络后重试"

    def _on_field_tag_reply_finished(
        self, request_id: int, reply: QNetworkReply
    ) -> None:
        if self._qr_reply is reply:
            self._qr_reply = None
        if request_id != self._qr_request_id or not self._qr_request_pending:
            reply.deleteLater()
            return
        self._finish_tag_lookup()

        status_value = reply.attribute(
            QNetworkRequest.Attribute.HttpStatusCodeAttribute
        )
        status = int(status_value) if status_value is not None else 0
        network_error = reply.error()
        payload = bytes(reply.readAll())
        reply.deleteLater()

        if status != 200 or network_error != QNetworkReply.NetworkError.NoError:
            message = (self._field_tag_http_error(status) if status and status != 200
                       else self._field_tag_network_error(network_error))
            errors = QNetworkReply.NetworkError
            retryable = status in TRANSIENT_TAG_HTTP or (status in (0, 200) and network_error in (
                errors.TimeoutError, errors.ConnectionRefusedError, errors.RemoteHostClosedError,
                errors.HostNotFoundError, errors.TemporaryNetworkFailureError, errors.NetworkSessionFailedError,
            ))
            self._on_qr_detection_failed(request_id, message, retryable=retryable)
            return

        try:
            info = parse_field_tag_response(payload)
        except FieldTagError as exc:
            self._on_qr_detection_failed(request_id, str(exc))
            return
        self._start_resolved_tag(request_id, info)

    def _start_resolved_tag(self, request_id, info):
        if request_id != self._qr_request_id or not self._qr_request_pending or self._shutting_down:
            return
        # 手输时仍需锁住登记人和挂牌，但选目录的时间不能计入网络超时。
        self._finish_tag_lookup()
        if self._device:
            try:
                self._device.check()
                if self._person != info.photographer:
                    raise DeviceError("登记人已改变，请重新核对姓名。")
            except DeviceError as exc:
                self._on_qr_detection_failed(request_id, str(exc))
                return
        if info.code != self._qr_request_code:
            self._on_qr_detection_failed(request_id, "返回的挂牌与请求不一致，不能开始采集")
            return
        if info.is_ck:
            self._on_qr_detection_failed(request_id, "CK 不需要采集照片。")
            return
        if info.source_reference.get("kind") == "external" and self.mode != "grain":
            self._on_qr_detection_failed(request_id, "外部材料只采集籽粒，请切换到「籽粒采集」")
            return
        if self.auto.enabled:
            self._set_qr_request_pending(False)
            self.auto.resolved(info)
            return
        reopen = self.auto.reopening
        if reopen and (reopen[0] != request_id or reopen[1] != info):
            self._on_qr_detection_failed(request_id, "本行信息已变化，请重新核对挂牌和拍摄人")
            return
        self._show_identity(info)
        ok, reason = self._spike_precheck()
        if not ok:
            self._clear_tag_identity()
            self._set_qr_request_pending(False)
            self.view.show_warning(reason, 8000)
            return
        started = self.spike_panel.start_with_prefix(self._row_storage.prefix, checked=True)
        if not started:
            self._clear_tag_identity()
        elif not self.classic and self.isVisible():
            # 输入框已收起，包括重开已拍满的行。清除上轮自动重置留下的输入提示。
            self._status("", side=True)
        self._set_qr_request_pending(False)
        if started and reopen:
            try:
                self.auto.select_single(reopen[2], reopen[3])
            except (ValueError, OSError) as exc:
                self.view.show_warning(f"未选中重拍位置，{exc}", 6500)

    def _show_identity(self, info):
        self._qr_info = info
        self._active_field_tag_code = info.code
        if self.reporter and not self._offline and not self._device:
            self.reporter.register_key(self.le_bearer_key.text(), info.photographer)
        self.sp_planting_year.setValue(info.year)
        self.cb_planting_location.setEditText(info.location)
        self.le_prefix.setText(info.code)
        self._draw_identity(info)

    def _draw_identity(self, info):
        if isinstance(info, CustomMaterial):
            if self.classic:
                self.lbl_planting_info.setText(
                    f"自定义材料 · 仅保存在本机\n群体 {info.population_name} · 拍摄人 {info.photographer_name}")
            else:
                self.material_area.show()
                self.material_name.setText(info.accession_no)
                self.material_name.show()
                self.material_row.setText("仅本机")
                self.material_row.show()
                self.lbl_planting_info.setText(f"群体  {info.population_name}")
                self.material_info.set_details((
                    ("材料名称或编号", info.accession_no), ("群体", info.population_name),
                    ("拍摄人", info.photographer_name), ("来源", "自定义材料，不计入网站统计"),
                ))
            return
        if self.classic:
            return classic_view.show_identity(self, info)
        population = info.planting_population['name'] if info.planting_population else '无群体'
        name = info.global_material['name'] or info.accession_no
        replicate = info.section.get('replicate') if info.section else None
        self.material_area.show()
        self.material_name.setText(name)
        self.material_name.show()
        self.material_row.setText(f"第 {info.row_no} 行")
        self.material_row.show()
        self.lbl_planting_info.setText(f"编号 {info.accession_no}      挂牌 {info.code}")
        self.material_info.set_details((
            ("材料名称", name), ("材料编号", info.accession_no), ("挂牌号", info.code),
            ("田间行号", info.row_no), ("田间重复", replicate),
            ("年份", info.year), ("地点", info.location), ("群体", population),
        ))

    def _spike_precheck(self) -> tuple[bool, str]:
        """工作流开始前置检查:保存文件夹必须已设(续拍检测和抓拍都依赖它)。
        没设则弹对话框让用户选;用户取消则返回未就绪。"""
        if self._save_dir is None:
            if not self._prompt_save_dir():
                return False, "未设置保存文件夹,已取消开始"
        try:
            self._prepare_reporting_context()
        except (OSError, ValueError) as exc:
            return False, str(exc)
        return True, ""

    def _spike_file_exists(self, rep: int, side: str) -> bool:
        """工作流面板用:对当前 prefix+save_dir+ext,某 (rep, side) 文件是否存在。
        麦穗 side 非空 → prefix_Rep{N}_{side};籽粒 side 空 → prefix_Rep{N}。"""
        if self._save_dir is None or self.spike_panel is None:
            return False
        prefix = self.spike_panel.workflow.prefix
        if not prefix:
            prefix = self.le_prefix.text().strip()
        if not prefix:
            return False
        ext = self.cb_format.currentText().lower()
        suffix = f"_{side}" if side else ""
        candidate = self._save_dir / f"{prefix}_Rep{rep}{suffix}.{ext}"
        return candidate.exists()

    def _on_workflow_state_changed(self, active: bool) -> None:
        """工作流启用/禁用时,锁定/解锁普通的文件名设置控件。"""
        if not active:
            self.spike_panel.locked = False
            self.auto.originals.clear()
            if self.auto.enabled:
                self.auto.invalidate(release=True)
            self.auto.render()
            self._clear_tag_identity()
            if self.custom_mode:
                self.le_prefix.clear()
            if self._deferred_bearer_key is not None:
                value, self._deferred_bearer_key = self._deferred_bearer_key, None
                self.set_bearer_key(value)
        self._update_prefix_source_controls()
        if active:
            self._sync_gallery_context()
            self.gallery.mark_complete(self.spike_panel.workflow.is_complete())
        if self.sp_repeat is not None:
            self.sp_repeat.setEnabled(not active)
        if self.cb_side is not None:
            self.cb_side.setEnabled(not active)

    def _on_workflow_completed(self) -> None:
        """全部 PASSED 后由 SpikePanel 发出 — 这里只做提示。"""
        self.gallery.mark_complete()
        if not self.auto.enabled:
            if self.capture_info is not None and self._row_storage is not None:
                self.auto.last_manual = self.capture_info, self._row_storage
            if self.custom_mode:
                self._status("本份材料已保存，群体名称将保留", side=True)
            else:
                self._status("✓ 本行采集已保存，1.5 秒后自动重置" if self.classic else "本行照片已保存", side=True)

    def _clear_prefix_after_workflow(self) -> None:
        """整轮工作流完成自动重置时清空品种前缀,防止下一品种忘改覆盖照片。"""
        self._clear_tag_identity()
        self.le_prefix.clear()
        if self.custom_mode:
            self.le_prefix.setFocus()
            message = "请输入下一份材料。换群体时请修改群体名称。"
        elif self._prefix_source == "manual":
            self.le_prefix.setFocus()
            message = "请输入下一张挂牌号再开始" if self.classic else "请输入下一张挂牌号。重拍可点击左侧照片。"
        else:
            message = "请识别下一张挂牌二维码"
        self._status(message, side=True)

    # ============================== 关闭 ==============================

    def shutdown(self) -> None:
        """关闭程序前调用,确保线程和设备资源被释放。"""
        self.device_control_requested.emit()
        if self.pipeline.owner_pending(self._owner):
            return False
        self._shutting_down = True
        self.auto.shutdown()
        self._lookup_pool.shutdown(wait=False, cancel_futures=True)
        self._capacity_timer.stop()
        self._sync_status_timer.stop()
        self.gallery.shutdown()
        if self._owns_pipeline:
            self.pipeline.shutdown()
        self._latest_preview_bgr = None
        self._clear_metadata_camera_cache()
        self._invalidate_qr_request()
        try:
            if self._stream is not None:
                self._stop_stream()
            if self.camera.is_connected():
                self.camera.disconnect()
        except Exception:
            log.exception("shutdown error")
            return False
