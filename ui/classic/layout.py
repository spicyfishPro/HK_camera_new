"""2.10 经典布局。仅构造控件与绘制原版提示，采集逻辑由同一 CaptureWidget 驱动。"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

import cv2
import numpy as np
from PyQt6.QtCore import Qt, QTimer, QRectF, QPointF, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap, QPainter, QColor, QPen, QPolygonF, QBrush
from PyQt6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QGridLayout, QGroupBox, QPushButton,
    QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QLabel, QCheckBox,
    QListWidget, QTabWidget, QSizePolicy, QButtonGroup,
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QGraphicsPolygonItem,
    QFrame, QScrollArea, QSplitter,
)

from core.device_auth import number as person_number
from core.quality import DEFAULT_THRESHOLD
from .capture_status import CaptureStatus, identity, position
from .photo_gallery import PhotoGallery
from .spike_panel import SpikePanel, WHEAT_SIDES, GRAIN_SIDES


class _MiniMap(QWidget):
    """左上角全景缩略图(放大后显示)。画缩略图 + 当前可视区黄框。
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
        p.setPen(QPen(QColor("#cccccc"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)
        # 可视区黄框
        if self._view_rect is not None:
            p.setPen(QPen(QColor("#FFEB3B"), 2))
            p.setBrush(QColor(255, 235, 59, 50))
            p.drawRect(self._view_rect)


class ImageView(QGraphicsView):
    """图像显示区,基于 QGraphicsView。

    交互(类似海康 MVS):
      - 滚轮:以鼠标为锚点缩放(0.05× ~ 50×)
      - 左键拖动:平移
      - 双击:在「适应窗口」与「100% 实际像素」之间切换
      - 右上角:显示当前缩放百分比
      - 左上角:放大后显示全景缩略图 + 可视区框

    保存路径不受显示缩放影响 — snap 走 stream.latest_frame 全分辨率快照。
    """

    _MIN_ZOOM = 0.02
    _MAX_ZOOM = 50.0
    _ZOOM_STEP = 1.2
    display_cleared = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # Scene + pixmap item
        self._scene = QGraphicsScene(self)
        self._pixmap_item = QGraphicsPixmapItem()
        self._pixmap_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._scene.addItem(self._pixmap_item)
        self._qr_outline_item = QGraphicsPolygonItem()
        qr_pen = QPen(QColor("#32CD32"), 4)
        qr_pen.setCosmetic(True)
        self._qr_outline_item.setPen(qr_pen)
        self._qr_outline_item.setBrush(QBrush(QColor(50, 205, 50, 35)))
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
        self.setBackgroundBrush(QColor("#000"))
        self.setFrameShape(QFrame.Shape.NoFrame)

        # 底部照片带展开时允许实时画面随剩余空间缩小，避免小屏裁切。
        self.setMinimumSize(240, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        self._has_first_frame: bool = False
        self._last_pix_size = None  # 记录尺寸,变化时重置 scene rect

        # 缩放百分比指示(右上角)
        self._zoom_label = QLabel(self.viewport())
        self._zoom_label.setStyleSheet(
            "background-color: rgba(0, 0, 0, 150);"
            "color: #ddd; padding: 4px 10px; border-radius: 4px;"
            "font-size: 11px;"
        )
        self._zoom_label.setText("—")
        self._zoom_label.hide()

        # 左上角全景缩略图(放大后才显示)
        self._minimap = _MiniMap(self.viewport())
        self._minimap.hide()
        self._MINIMAP_MAX = 180   # 缩略图长边像素

        # Overlay 警告 label(顶部居中)
        self._overlay = QLabel(self.viewport())
        self._overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overlay.setTextFormat(Qt.TextFormat.PlainText)
        self._overlay.setWordWrap(True)
        self._overlay.setStyleSheet(
            "background-color: rgba(180, 0, 0, 235);"
            "color: #FFEB3B;"
            "font-size: 24px;"
            "font-weight: 700;"
            "padding: 14px 28px;"
            "border-radius: 10px;"
            "border: 3px solid #FFEB3B;"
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
            if not self._has_first_frame:
                self._has_first_frame = True
                self.fit_to_window()
        # 放大状态下刷新缩略图内容(跟着实时画面更新)
        if self._minimap.isVisible():
            self._update_minimap()

    def clear_display(self) -> None:
        self.clear_qr_outline()
        self._pixmap_item.setPixmap(QPixmap())
        self._has_first_frame = False
        self._last_pix_size = None
        self._zoom_label.hide()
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

    def show_warning(self, text: str, duration_ms: int = 3000) -> None:
        """画面顶部居中叠加红底黄字警告,持续 duration_ms 毫秒。"""
        self._overlay.setText(text)
        self._overlay.adjustSize()
        self._overlay.raise_()
        self._overlay.show()
        self._position_overlay()
        QTimer.singleShot(0, self._position_overlay)
        self._overlay_timer.start(duration_ms)

    # ---------------- 缩放控制 ----------------

    def fit_to_window(self) -> None:
        if self._pixmap_item.pixmap().isNull():
            return
        self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)
        self._update_zoom_label()
        self._update_minimap()

    def zoom_actual(self) -> None:
        """1:1 实际像素。"""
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
        self._zoom_label.setText(f"缩放 {pct}%  (双击切换 fit/100%)")
        self._zoom_label.adjustSize()
        self._zoom_label.show()
        self._zoom_label.raise_()
        self._position_zoom_label()

    def _position_zoom_label(self) -> None:
        vw = self.viewport().width()
        self._zoom_label.move(
            max(0, vw - self._zoom_label.width() - 10),
            10,
        )

    def _position_overlay(self) -> None:
        if self._overlay.isHidden():
            return
        self._overlay.setMaximumWidth(max(1, self.viewport().width() - 12))
        self._overlay.adjustSize()
        x = max(0, (self.viewport().width() - self._overlay.width()) // 2)
        self._overlay.move(x, 20)

    def _update_minimap(self) -> None:
        """放大(整图装不下)时,左上角显示全景缩略图 + 可视区黄框;否则隐藏。"""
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
        self._position_zoom_label()
        self._update_minimap()


def build(self, host) -> None:
    outer = QVBoxLayout(host)
    outer.setContentsMargins(0, 0, 0, 0)
    self.banner = CaptureStatus(host)
    outer.addWidget(self.banner)
    self._capture_splitter = QSplitter(Qt.Orientation.Vertical)
    outer.addWidget(self._capture_splitter)
    top = QWidget()
    root = QHBoxLayout(top)
    root.setContentsMargins(6, 6, 6, 6)
    root.setSpacing(6)

    # ---- 左栏 ----
    left = QVBoxLayout()
    left.setSpacing(6)
    left.addWidget(_build_device_ops_group(self))
    left.addWidget(_build_filename_group(self))
    # 麦穗:正/反两张;籽粒:每重复一张、无正反。两者都有工作流面板。
    if self.mode == "wheat":
        self.spike_panel = SpikePanel(title="麦穗工作流", sides=WHEAT_SIDES,
                                      default_reps=self.reps)
    else:
        self.spike_panel = SpikePanel(title="籽粒工作流", sides=GRAIN_SIDES,
                                      default_reps=self.reps)
    self.spike_panel.set_prefix_clearer(self._clear_prefix_after_workflow)
    self.spike_panel.set_disk_checker(self._spike_file_exists)
    self.spike_panel.set_precheck(self._spike_precheck)
    self.spike_panel.start_requested.connect(self._on_workflow_start_requested)
    self.spike_panel.workflow_state_changed.connect(self._on_workflow_state_changed)
    self.spike_panel.workflow_completed.connect(self._on_workflow_completed)
    # 前缀或格式变了 → 面板要重新扫盘
    self.le_prefix.textChanged.connect(
        lambda _: self.spike_panel.request_refresh()
        if self.spike_panel is not None else None
    )
    self.cb_format.currentIndexChanged.connect(
        lambda _: self.spike_panel.request_refresh()
        if self.spike_panel is not None else None
    )
    left.addWidget(self.spike_panel)
    dev_list = _build_device_list_group(self)
    dev_list.setMinimumHeight(110)   # 给设备列表一个下限,矮屏不被压没
    left.addWidget(dev_list)
    left.addWidget(_build_device_info_group(self))
    # 尾部弹性:大屏时多余空间留在底部(控件顶部对齐、完整显示);
    # 矮屏时内容超出 → 外层滚动区出现滚动条,绝不裁剪。
    left.addStretch(1)

    left_widget = QWidget()
    left_widget.setLayout(left)
    left_scroll = _wrap_scroll(left_widget)

    # ---- 中间显示 ----
    self.view = ImageView()

    # ---- 右栏 ----
    right = QVBoxLayout()
    right.setSpacing(6)
    right.addLayout(_build_capture_buttons(self))
    # 保存成功提示音(默认不开)— 勾选框带白色轮廓,深色背景下醒目
    self.cb_sound = QCheckBox("质量通过提示音（可拍下一张）")
    self.cb_sound.setChecked(False)
    self.cb_sound.setToolTip("质量检查通过后提示可以切换姿势；图片继续后台保存")
    self.cb_sound.setStyleSheet(
        "QCheckBox::indicator {"
        "  width: 15px; height: 15px;"
        "  border: 2px solid #ffffff;"
        "  border-radius: 3px;"
        "  background: transparent;"
        "}"
        "QCheckBox::indicator:checked {"
        "  background: #4caf50;"           # 勾上后绿色填充
        "  border: 2px solid #ffffff;"
        "}"
    )
    right.addWidget(self.cb_sound)
    # 参数页用 tab 自带滚动,这里 stretch=1 让它吃掉竖向空间
    self.param_tabs = _build_param_tabs(self)
    right.addWidget(self.param_tabs, stretch=1)

    right_widget = QWidget()
    right_widget.setLayout(right)
    right_scroll = _wrap_scroll(right_widget)

    root.addWidget(left_scroll)
    root.addWidget(self.view, stretch=1)
    root.addWidget(right_scroll)
    self._capture_splitter.addWidget(top)
    self.gallery = PhotoGallery(self.pipeline, host)
    self.gallery.retry_requested.connect(self.pipeline.retry)
    self._capture_splitter.addWidget(self.gallery)
    self._capture_splitter.setStretchFactor(0, 1)
    self._capture_splitter.setStretchFactor(1, 0)
    self._capture_splitter.setSizes([610, 190])
    self.le_prefix.editingFinished.connect(self._sync_gallery_context)
    self.cb_format.currentTextChanged.connect(self._format_changed)


def _wrap_scroll(inner: QWidget) -> QScrollArea:
    """把控制栏包进竖向滚动区:放不下就滚动,保证所有控件/按键都能显示完整。
    为系统字体及滚动条预留宽度，超长设备信息允许横向滚动。"""
    sa = QScrollArea()
    sa.setWidget(inner)
    sa.setWidgetResizable(True)
    sa.setFixedWidth(334)
    sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    sa.setFrameShape(QFrame.Shape.NoFrame)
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


def _build_filename_group(self) -> QGroupBox:
    gb = QGroupBox("材料采集")
    lay = QGridLayout(gb)
    lay.setContentsMargins(8, 8, 8, 8)
    lay.setVerticalSpacing(6)

    row = 0
    source_buttons = QHBoxLayout()
    source_buttons.setSpacing(4)
    self.btn_prefix_manual = QPushButton("手输挂牌")
    self.btn_prefix_qr = QPushButton("扫码识别")
    self.btn_prefix_custom = QPushButton("自定义材料")
    source_style = (
        "QPushButton:checked {"
        " background-color: #f29429; color: #1a1a1a;"
        " border: 1px solid #ffb45e; font-weight: 600;"
        "}"
    )
    self.prefix_source_group = QButtonGroup(self.btn_prefix_manual)
    self.prefix_source_group.setExclusive(True)
    for item in (self.btn_prefix_manual, self.btn_prefix_qr, self.btn_prefix_custom):
        item.setCheckable(True)
        item.setStyleSheet(source_style)
        self.prefix_source_group.addButton(item)
        source_buttons.addWidget(item)
    self.btn_prefix_manual.setChecked(True)
    lay.addLayout(source_buttons, row, 0, 1, 3)

    row += 1
    self.lbl_population = QLabel("群体")
    self.le_population = QLineEdit()
    lay.addWidget(self.lbl_population, row, 0)
    lay.addWidget(self.le_population, row, 1, 1, 2)
    row += 1
    self.lbl_prefix = QLabel("挂牌编号")
    lay.addWidget(self.lbl_prefix, row, 0)
    self.le_prefix = QLineEdit()
    self.le_prefix.setPlaceholderText("如 PCJ1")
    lay.addWidget(self.le_prefix, row, 1, 1, 2)
    row += 1
    self.lbl_planting_info = QLabel("请扫码或输入挂牌号，联网确认田间行后开始。")
    self.lbl_planting_info.setTextFormat(Qt.TextFormat.PlainText)
    self.lbl_planting_info.setWordWrap(True)
    self.lbl_planting_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    lay.addWidget(self.lbl_planting_info, row, 0, 1, 3)

    row += 1
    self.lbl_bearer_key = QLabel("Bearer 密钥:")
    lay.addWidget(self.lbl_bearer_key, row, 0)
    self.le_bearer_key = QLineEdit()
    self.le_bearer_key.setEchoMode(QLineEdit.EchoMode.Password)
    self.le_bearer_key.setPlaceholderText("仅保存在本次运行内存中")
    lay.addWidget(self.le_bearer_key, row, 1, 1, 2)
    row += 1
    self.lbl_scope = QLabel("种植年份 / 地点:")
    lay.addWidget(self.lbl_scope, row, 0, 1, 3)
    row += 1
    self.sp_planting_year = QSpinBox()
    self.sp_planting_year.setRange(1900, 2200)
    self.sp_planting_year.setValue(datetime.now().year)
    self.cb_planting_location = QComboBox()
    self.cb_planting_location.setEditable(True)
    self.cb_planting_location.setMinimumContentsLength(5)
    self.cb_planting_location.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    source_fields = QHBoxLayout()
    source_fields.addWidget(self.sp_planting_year)
    source_fields.addWidget(self.cb_planting_location, stretch=1)
    lay.addLayout(source_fields, row, 0, 1, 3)
    if self.reporter:
        recent = self.reporter.outbox.get('scope_' + self.mode, {})
        self.sp_planting_year.setValue(recent.get('year', datetime.now().year))
        self.cb_planting_location.setEditText(recent.get('location', ''))
    self.sp_planting_year.valueChanged.connect(self._refresh_source_options)
    row += 1
    self.lbl_sync = QLabel("拍照统计：准备就绪")
    self.lbl_sync.setTextFormat(Qt.TextFormat.PlainText)
    self.lbl_sync.setWordWrap(True)
    self.lbl_sync.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    lay.addWidget(self.lbl_sync, row, 0, 1, 3)
    row += 1
    self.btn_sync_retry = QPushButton("重试同步")
    self.btn_sync_retry.clicked.connect(self._retry_progress_sync)
    self.le_bearer_key.editingFinished.connect(self._register_progress_key)
    lay.addWidget(self.btn_sync_retry, row, 1, 1, 2)

    # 重复序号和"正/侧"由工作流接管,这里不再展示;两者均为 None
    self.sp_repeat = None  # type: ignore
    self.cb_side = None    # type: ignore

    row += 1
    lay.addWidget(QLabel("文件格式:"), row, 0)
    self.cb_format = QComboBox()
    self.cb_format.addItems(["PNG", "JPG", "TIFF"])
    self.cb_format.setCurrentText(self._preferred_format)
    lay.addWidget(self.cb_format, row, 1, 1, 2)

    row += 1
    lay.addWidget(QLabel("保存路径:"), row, 0)
    self.lbl_save_dir = QLabel("(未设置)")
    self.lbl_save_dir.setWordWrap(True)
    # Windows 路径的长片段不能成为整列的最小宽度。
    self.lbl_save_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    self.lbl_save_dir.setStyleSheet("color: #777; font-style: italic;")
    lay.addWidget(self.lbl_save_dir, row, 1, 1, 2)

    row += 1
    self.btn_choose_dir = QPushButton("更换路径")
    lay.addWidget(self.btn_choose_dir, row, 1, 1, 2)

    return gb


def _build_device_list_group(self) -> QGroupBox:
    gb = QGroupBox("设备列表")
    lay = QVBoxLayout(gb)
    self.lst_devices = QListWidget()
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
        lab.setStyleSheet("font-size: 11px;")
        lay.addWidget(lab)
    return gb


def _build_capture_buttons(self) -> QHBoxLayout:
    lay = QHBoxLayout()
    self.btn_stream = QPushButton("连续采集")
    self.btn_single = QPushButton("单次采集")
    self.btn_snap = QPushButton("抓拍")
    for b in (self.btn_stream, self.btn_single, self.btn_snap):
        b.setMinimumHeight(36)
        lay.addWidget(b)
    return lay


def _build_param_tabs(self) -> QTabWidget:
    tabs = QTabWidget()
    tabs.addTab(_build_camera_param_tab(self), "相机参数")
    tabs.addTab(_build_image_process_tab(self), "图像处理")
    return tabs


def _build_camera_param_tab(self) -> QWidget:
    w = QWidget()
    lay = QGridLayout(w)
    lay.setContentsMargins(10, 10, 10, 10)
    lay.setVerticalSpacing(10)

    r = 0
    lay.addWidget(QLabel("曝光时间(μs):"), r, 0)
    self.sp_exposure = QDoubleSpinBox()
    self.sp_exposure.setRange(1.0, 10_000_000.0)
    self.sp_exposure.setDecimals(2)
    self.sp_exposure.setValue(8000.0)
    self.sp_exposure.setKeyboardTracking(False)
    lay.addWidget(self.sp_exposure, r, 1, 1, 2)

    r += 1
    lay.addWidget(QLabel("增益:"), r, 0)
    self.sp_gain = QDoubleSpinBox()
    self.sp_gain.setRange(0.0, 30.0)
    self.sp_gain.setDecimals(2)
    self.sp_gain.setValue(0.0)  # 默认增益 0,连相机后会强制写回相机
    self.sp_gain.setKeyboardTracking(False)
    lay.addWidget(self.sp_gain, r, 1, 1, 2)

    r += 1
    lay.addWidget(QLabel("白平衡模式:"), r, 0)
    self.cb_wb = QComboBox()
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
    self.lbl_wb_preset.setStyleSheet("color: #888; font-size: 11px;")
    lay.addWidget(self.lbl_wb_preset, r, 0, 1, 3)

    r += 1
    # 手动 R/G/B 增益(整数节点,典型 0-4095,1024 ≈ unity)
    lay.addWidget(QLabel("R 增益:"), r, 0)
    self.sp_wb_r = QSpinBox()
    self.sp_wb_r.setRange(0, 4095)
    self.sp_wb_r.setSingleStep(16)
    self.sp_wb_r.setKeyboardTracking(False)
    lay.addWidget(self.sp_wb_r, r, 1, 1, 2)

    r += 1
    lay.addWidget(QLabel("G 增益:"), r, 0)
    self.sp_wb_g = QSpinBox()
    self.sp_wb_g.setRange(0, 4095)
    self.sp_wb_g.setSingleStep(16)
    self.sp_wb_g.setKeyboardTracking(False)
    lay.addWidget(self.sp_wb_g, r, 1, 1, 2)

    r += 1
    lay.addWidget(QLabel("B 增益:"), r, 0)
    self.sp_wb_b = QSpinBox()
    self.sp_wb_b.setRange(0, 4095)
    self.sp_wb_b.setSingleStep(16)
    self.sp_wb_b.setKeyboardTracking(False)
    lay.addWidget(self.sp_wb_b, r, 1, 1, 2)

    r += 1
    lay.addWidget(QLabel("图像旋转角度:"), r, 0)
    self.cb_rotate = QComboBox()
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
    self.sp_brightness = QSpinBox()
    self.sp_brightness.setRange(0, 4095)
    self.sp_brightness.setValue(50)
    self.sp_brightness.setKeyboardTracking(False)
    self.sp_brightness.setToolTip(_ISP_TIP)
    lay.addWidget(self.sp_brightness, r, 1)

    r += 1
    lay.addWidget(QLabel("Gamma:"), r, 0)
    self.sp_gamma = QDoubleSpinBox()
    self.sp_gamma.setRange(0.0, 4.0)
    self.sp_gamma.setDecimals(2)
    self.sp_gamma.setValue(1.0)
    self.sp_gamma.setKeyboardTracking(False)
    self.sp_gamma.setToolTip(_ISP_TIP)
    lay.addWidget(self.sp_gamma, r, 1)

    r += 1
    lay.addWidget(QLabel("色度:"), r, 0)
    self.sp_saturation = QSpinBox()
    self.sp_saturation.setRange(0, 4095)
    self.sp_saturation.setValue(128)
    self.sp_saturation.setKeyboardTracking(False)
    self.sp_saturation.setToolTip(_ISP_TIP)
    lay.addWidget(self.sp_saturation, r, 1)

    r += 1
    lay.addWidget(QLabel("对比度:"), r, 0)
    self.sp_contrast = QSpinBox()
    self.sp_contrast.setRange(0, 4095)
    self.sp_contrast.setValue(50)
    self.sp_contrast.setKeyboardTracking(False)
    self.sp_contrast.setToolTip(_ISP_TIP)
    lay.addWidget(self.sp_contrast, r, 1)

    r += 1
    lay.addWidget(QLabel("锐度:"), r, 0)
    self.sp_sharpness = QSpinBox()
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
    sep.setStyleSheet("color: #c8c8c8; font-weight: 500; margin-top: 8px;")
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
    self.lbl_ffc_status.setStyleSheet("color: #888; font-size: 11px;")
    lay.addWidget(self.lbl_ffc_status, r, 0, 1, 2)

    # ---- 图像质量(BRISQUE)----
    r += 1
    sep2 = QLabel("图像质量(BRISQUE)")
    sep2.setStyleSheet("color: #c8c8c8; font-weight: 500; margin-top: 8px;")
    lay.addWidget(sep2, r, 0, 1, 2)

    r += 1
    self.lbl_brisque_last = QLabel("本张: —")
    self.lbl_brisque_last.setStyleSheet("font-size: 14px; font-weight: 600;")
    lay.addWidget(self.lbl_brisque_last, r, 0, 1, 2)

    r += 1
    lay.addWidget(QLabel("不合格阈值:"), r, 0)
    self.sp_brisque_threshold = QDoubleSpinBox()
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
    self.lbl_brisque_stats.setStyleSheet("color: #aaa; font-size: 11px;")
    lay.addWidget(self.lbl_brisque_stats, r, 0, 1, 2)

    r += 1
    self.lbl_brisque_hint = QLabel(
        "评分原理:BRISQUE 越低越好(0=最佳,超过阈值不合格)\n"
        "日志: logs/capture_log.csv"
    )
    self.lbl_brisque_hint.setStyleSheet("color: #777; font-size: 10px;")
    self.lbl_brisque_hint.setWordWrap(True)
    lay.addWidget(self.lbl_brisque_hint, r, 0, 1, 2)

    r += 1
    lay.setRowStretch(r, 1)
    return w


def refresh_sync_status(self):
    self.lbl_sync.show()
    local_failure = bool(self.reporter and self.reporter.failed_local)
    self.btn_sync_retry.setVisible(bool(self._device or not self._offline or local_failure))
    self.btn_sync_retry.setText("重试写入队列" if self._offline and not self._device else "重试同步")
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
            if self.custom_mode and not count and not error:
                self.lbl_sync.hide()
                self.btn_sync_retry.hide()
                return
            message = (f"挂牌记录待同步 {count} 条" if self.custom_mode
                       else f"{source} · 待同步 {count} 条 · 有网自动补传")
            self.lbl_sync.setText(message + ("\n" + error if error else ""))
            self.lbl_sync.setToolTip(f"最近同步 {self.reporter.last_success or '—'}")
            return
        if self._offline:
            message = f"本地库 · 待同步 {count} 条 · 已暂停联网"
            if local_failure:
                message += "\n照片已保存，队列写入失败，请检查磁盘并重试"
            elif rejected:
                message += f"\n{rejected}"
            self.lbl_sync.setText(message)
            self.lbl_sync.setToolTip("切回联网查询，输入拍摄人本人的密钥即可补传。")
            return
        error = self.reporter.error or rejected
        self.lbl_sync.setText(f"待同步 {count} 条；最近成功 {self.reporter.last_success or '—'}"
                              + (f"\n{error}" if error else ''))
        self.lbl_sync.setToolTip(error)
        if self.reporter.contexts != self._last_context_options:
            self._last_context_options = list(self.reporter.contexts)
            self._refresh_source_options()
    except Exception:
        self.lbl_sync.setText('无法读取统计队列，请检查磁盘；照片保存独立运行')


def show_identity(self, info):
    population = info.planting_population['name'] if info.planting_population else '无群体'
    name = info.global_material['name'] or '未填写名称'
    replicate = info.section.get('replicate') if info.section else None
    attribution = (f"登记人 {self._person['display_name']} · {person_number(self._person['id'])}\n"
                   if self._device else "")
    self.lbl_planting_info.setText(
        attribution + f"{info.year} · {info.location} · {population}\n"
        f"当前编号 {info.accession_no} · {name}\n"
        f"第 {info.row_no} 行 · 挂牌 {info.code}" + (f" · 田间重复 {replicate}" if replicate else ''))


def clear_identity(self):
    if self._device:
        if self._offline and not self._tag_db:
            message = self._tag_db_error or "请选择本地挂牌库。"
        elif not self._person:
            message = "请先确认设备授权，在右上角输入姓名并登记。"
        else:
            message = f"拍摄人 {self._person['display_name']} · {person_number(self._person['id'])}，请扫码或输入挂牌号。"
    elif not self._offline:
        message = "请扫码或输入挂牌号，联网确认田间行后开始。"
    elif not self._tag_db:
        message = self._tag_db_error or "请先选择离线挂牌库。"
    elif not self._offline_photographer_id:
        message = "请在右上角选择自己的拍摄账号，联网补传时需使用该账号密钥。"
    else:
        message = "本地库已就绪，请扫码或输入挂牌号。"
    self.lbl_planting_info.setText(message)


def render(self):
    tab, wf = self.tab, self.wf
    if tab._shutting_down:
        return
    if not self.enabled and not (wf.is_complete() or wf.retaking):
        self.bar.hide()
        return
    if tab.pipeline.has_failures:
        self._show("error", "保存失败 · 已暂停抓拍", "请在失败照片所在页的照片带重试保存，成功后再换料。")
        return
    if self.enabled:
        if not tab._brisque_ok:
            self._show("error", "质量评分不可用", "请检查评分模型，完整解压软件后重新打开。")
            return
        if tab._snap_in_flight:
            self._show("locked", "拍摄中 · 正在核对快门画面", "请保持位置，等待核对挂牌和质量。")
            return
        if self.error:
            title = "等待自动重试" if self.retrying else "无法采集 · 请核对挂牌与设置"
            self._show("error", title, self.error, "retry", "重新核验")
            return
        if not self._last_frame:
            if self.scan_error:
                self._show("error", "暂停抓拍", self.scan_error)
            else:
                self._show("waiting", "等待识别", "请开启连续采集，将一张挂牌放入画面。识别后按空格抓拍。")
            return
        if self.scan_error:
            if not self._saw_tag and not self.panel.locked and "未找到" in self.scan_error:
                self._show("waiting", "等待识别", "将一张清晰、完整的挂牌置于画面内。")
            else:
                locked = f"已锁定 {identity(tab._qr_info)}。 " if self.panel.locked and tab._qr_info else ""
                self._show("error", "暂停抓拍 · 请核对画面", locked + self.scan_error)
            return
        code = self.scanner.stable
        if self.expected and code and code != self.expected:
            self._show("error", "切换后挂牌不符", f"请放回 {self.expected}，当前检测到 {code}。", "retry", "重新识别")
            return
        if not code or not self.info or self.info.code != code or tab._qr_request_pending:
            self._show("reading", "正在识别" + (f" · {code}" if code else ""),
                       "正在核验田间行，请稍候。" if code else "保持挂牌稳定，等就绪后再按空格。")
            return
        if self._conflict():
            a, b = tab._qr_info, self.info
            if tab._pending():
                self._show("locked", "拍摄中 · 正在保存上一份", f"{identity(a)} 保存后再核对 {identity(b)}。")
            elif self.declined == b.code:
                self._show("error", f"已保留 {identity(a)}", f"当前为 {identity(b)}。请放回原挂牌，或重新确认切换。",
                           "review", "重新确认切换")
            else:
                self._show("error", f"是否提前结束 {a.accession_no} 并切换到 {b.accession_no}？",
                           f"{identity(a)}  已保存 {wf.saved_count}/{len(wf.steps())}  ·  {self.unfinished()}\n"
                           f"新挂牌  {identity(b)}  ·  已保存的照片会保留，可稍后续拍。",
                           "switch", "提前结束并切换", "保留当前材料")
            return
        if not (tab._save_root or tab._save_dir):
            self._show("waiting", identity(self.info), "请选择本次拍摄的保存根目录。", "folder", "选择保存根目录")
            return
        if not self.matched():
            self._show("reading", "正在核对保存位置", identity(self.info))
            return
    if not tab.capture_info:
        self.bar.hide()
        return
    if self.present_single():
        return
    who = identity(tab.capture_info)
    progress = f"已保存 {wf.saved_count}/{len(wf.steps())}"
    if wf.is_complete() and not tab._pending():
        hint = "请换下一份材料" if self.enabled else "请重置后输入下一张挂牌号"
        if tab.custom_mode:
            hint = "即将清空材料名称，群体名称保留" if self.panel.auto_reset_pending else "换料请点「重置」"
        self._show("complete", f"完成 · {who} · {progress}", f"{hint}。是否覆盖重拍？未选择时保留全部原图。",
                   "retake", "选择重拍位置")
    elif wf.current_step() is None or not tab.pipeline.can_accept(tab._estimated_capture_bytes()):
        self._show("locked", "拍摄中 · 后台保存中", f"{who} · {progress}，请稍候。")
    else:
        step = position(wf.current_step())
        if self.panel.locked:
            next_label = "重拍" if wf.retaking else "下一张"
            self._show("locked", f"拍摄中 · {next_label} {step} · 已锁定 {who}",
                       f"{progress}    ·    按空格或点抓拍")
        else:
            self._show("ready", f"就绪 · {who}", f"{progress}    下一张 {step}    ·    按空格或点抓拍")
