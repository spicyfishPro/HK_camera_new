"""当前材料的正侧面对照照片栏。目录与图像读取在低优先级线程进行。"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import (
    Qt,
    QSize,
    QPoint,
    QRect,
    QAbstractListModel,
    QModelIndex,
    QTimer,
    QObject,
    QThread,
    pyqtSignal,
)
from PyQt6.QtGui import QFont, QPainter, QPen, QColor, QImage, QPixmap, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QWidget,
    QFrame,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QListView,
    QDialog,
    QComboBox,
    QGraphicsScene,
    QGraphicsPixmapItem,
    QStyledItemDelegate,
    QStyle,
)

from .controls import ChoiceBox, FittingLabel, button, icon, label, set_symbol
from .style import themed
from .style import (
    ACCENT, ACTIVE_BG, BORDER, DANGER, ERROR, ERROR_BG, INK, MUTED, ON_PRIMARY, PAPER,
    PROGRESS_BG, PROGRESS_TEXT, SUCCESS, SURFACE, canvas, color,
)
from .photo_actions import PhotoAction, PhotoView, outside, photo_tip
from core.capture_pipeline import CaptureEvent, preview
from core.photo_catalog import scan_material, ThumbnailCache

log = logging.getLogger(__name__)


def _paint(role):
    return QColor(color(role))


STATES = {
    "missing": "未拍",
    "history": "已有照片",
    "preparing": "取帧 / 评分中",
    "quality": "待保存",
    "queued": "等待保存",
    "saving": "保存中",
    "saved": "已保存",
    "failed": "保存失败",
    "capture_failed": "抓拍失败",
}


def qimage(bgr):
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    return QImage(rgb.data, w, h, rgb.strides[0], QImage.Format.Format_RGB888).copy()


@dataclass
class PhotoEntry:
    key: str
    path: Path | None
    rep: int | None
    side: str | None
    state: str = "history"
    raw_path: Path | None = None
    score: float | None = None
    passed: bool = True
    message: str = ""
    modified: float = 0.0
    sequence: int = 0

    @property
    def label(self):
        rep = f"Rep{self.rep}" if self.rep else "未指定"
        return rep + {"front": "  正面", "side": "  侧面"}.get(self.side, "")

    @property
    def quality(self):
        if self.score is None:
            return (
                "质量未知"
                if self.state == "history"
                else "无评分"
                if self.state in ("saved", "queued", "saving")
                else ""
            )
        return f"{'质量合格' if self.passed else '质量不合格'} {self.score:.1f}"


class _Loader(QObject):
    finished = pyqtSignal(object)

    def __init__(self, pipeline):
        super().__init__()
        self.pipeline = pipeline

    def run(self, request):
        generation, token, kind, payload = request
        started = time.perf_counter()
        try:
            if kind == "scan":
                result = scan_material(*payload)
            else:
                key, path, raw, side = payload
                result = (
                    self.pipeline.image_preview(key, raw, side)
                    if self.pipeline
                    else None
                )
                if result is None:
                    if path is None:
                        raise RuntimeError("照片尚未生成预览")
                    buf = np.fromfile(str(path), np.uint8)
                    result = cv2.imdecode(buf, cv2.IMREAD_COLOR)
                    if result is None:
                        raise RuntimeError("无法读取图片，文件可能损坏")
                    if side:
                        result = preview(result, side)
                result = qimage(result)
            error = ""
        except Exception as exc:
            result, error = None, str(exc)
        log.debug(
            "gallery load kind=%s elapsed=%.3fs", kind, time.perf_counter() - started
        )
        self.finished.emit((generation, token, kind, result, error))


class PhotoListModel(QAbstractListModel):
    def __init__(self, gallery):
        super().__init__(gallery)
        self.gallery = gallery
        self.entries: list[PhotoEntry] = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role):
        if not index.isValid() or index.row() >= len(self.entries):
            return None
        e = self.entries[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            count = len(self.gallery.variants(e))
            current = (e.rep, e.side or "") == self.gallery.current
            status = "下一张" if current and e.state == "missing" else STATES[e.state]
            if outside(self.gallery, e):
                status = "目标外，已保留"
            return f"{e.label}{'  +' + str(count - 1) if count > 1 else ''}\n{status}\n{e.quality}"
        if role == Qt.ItemDataRole.DecorationRole:
            image = self.gallery.cache.get(e.key)
            if image is not None:
                return QPixmap.fromImage(image).scaled(
                    108,
                    86,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            self.gallery.request_thumbnail(e)
        if role == Qt.ItemDataRole.ToolTipRole:
            return "\n".join(
                filter(
                    None,
                    [
                        e.label,
                        STATES[e.state],
                        e.quality,
                        photo_tip(self.gallery, e),
                        str(e.path) if e.path else "",
                        e.message,
                    ],
                )
            )
        if role == Qt.ItemDataRole.ForegroundRole:
            if e.state in ("failed", "capture_failed") or not e.passed:
                return _paint(ERROR)
            if e.state in ("saved", "history"):
                return _paint(SUCCESS)
            if e.state == "missing":
                return _paint(ACCENT if (e.rep, e.side or "") == self.gallery.current else MUTED)
            return _paint(PROGRESS_TEXT)
        if (
            role == Qt.ItemDataRole.BackgroundRole
            and (e.rep, e.side or "") == self.gallery.current
        ):
            return _paint(ACTIVE_BG)
        return None

    def replace_entries(self, entries):
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()


class PositionList(QListView):
    """同一个 Rep 的两张照片占同一排。窄屏降低行高，仍保留文字。"""

    def __init__(self, gallery):
        super().__init__()
        self.gallery = gallery
        self.setObjectName("positionList")
        self.setAccessibleName("本行照片，按采样重复和视角排列")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("QListView { background: transparent; outline: none; border: none; }")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setSpacing(0)
        self.setUniformItemSizes(True)
        self.setMinimumHeight(150)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self.fit_positions()

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        if not self.model() or self.model().rowCount():
            return
        area = self.viewport().rect()
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        wheat = self.gallery.mode == "wheat"
        goal = getattr(self.gallery, "target", 3)
        items = ("正面", "侧面") if wheat else tuple(f"Rep {n}" for n in range(1, min(3, goal)+1))
        if not wheat and goal > 3:
            items = ("Rep 1", "…", f"Rep {goal}")
        cell = min(70, (area.width() - 10) // len(items))
        left = (area.width() - cell * len(items)) // 2
        for offset, text in enumerate(items):
            x, y = left + offset * cell, area.center().y() - 32
            painter.setBrush(_paint(SURFACE))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(x+3, y, cell-6, 66, 7, 7)
            icon("wheat" if wheat else "grain", MUTED, 27).paint(
                painter, x + cell//2 - 13, y + 8, 27, 27)
            painter.setPen(_paint(MUTED))
            painter.drawText(QRect(x, y + 37, cell, 22), Qt.AlignmentFlag.AlignCenter, text)
        painter.end()

    def fit_positions(self):
        grain = self.gallery.mode == "grain"
        columns = 1 if grain else 2
        # Qt 的 IconMode 在测量时会预留滚动条宽度。动态滚动条反复
        # 挤压两列，可能造成一列和两列之间来回切换。按行数确定是否溢出。
        bounds = self.contentsRect()
        rows = (self.model().rowCount() + columns - 1) // columns if self.model() else 0
        height = max(72, min((bounds.height() - 1) // (3 if grain else 5),
                             270 if grain else 184))
        scroll = rows * height > bounds.height()
        policy = (Qt.ScrollBarPolicy.ScrollBarAlwaysOn if scroll
                  else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if policy != self.verticalScrollBarPolicy():
            self.setVerticalScrollBarPolicy(policy)
        width = bounds.width() - (self.verticalScrollBar().sizeHint().width() if scroll else 0)
        grid = QSize(max(1, (width - 1) // columns), height)
        if grid != self.gridSize():
            self.setGridSize(grid)


class PhotoDelegate(QStyledItemDelegate):
    """照片完整等比显示，当前位置、失败与已保存同时有文字或图标。"""

    def sizeHint(self, option, index):
        return index.model().gallery.list.gridSize()

    def paint(self, painter, option, index):
        gallery = index.model().gallery
        entry = index.model().entries[index.row()]
        current = (entry.rep, entry.side or "") == gallery.current
        selected = bool(option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_HasFocus))
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver) and entry.path is not None
        failed = entry.state in ("failed", "capture_failed") or not entry.passed
        saved = entry.state in ("saved", "history")
        empty = entry.state == "missing"
        rect = option.rect.adjusted(4, 4, -4, -4)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        fg = ERROR if failed else ACCENT if current else INK if saved else MUTED
        bg = ERROR_BG if failed else ACTIVE_BG if current else SURFACE if empty else PAPER
        border = ERROR if failed else ACCENT if current or selected or hover else BORDER
        painter.setBrush(_paint(bg))
        pen = QPen(_paint(border), 2 if current or selected or failed else 1)
        if empty and not current:
            pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 7, 7)
        box = rect.adjusted(5, 5, -5, -25)
        center = box.center()
        photo = gallery.cache.get(entry.key)
        font = option.font
        font.setPixelSize(12 if rect.width() < 120 else 13)
        font.setWeight(QFont.Weight.DemiBold if current else QFont.Weight.Medium)
        painter.setFont(font)
        if photo is not None:
            size = photo.size().scaled(box.size(), Qt.AspectRatioMode.KeepAspectRatio)
            target = QRect(QPoint(0, 0), size)
            target.moveCenter(center)
            painter.drawImage(target, photo)
        elif empty:
            hint = "下一张" if current else ""
            message_box = QRect(box)
            if current and box.height() >= 52:
                icon("camera", ACCENT, 22).paint(painter, center.x()-11, center.y()-23, 22, 22)
                message_box.moveCenter(center + QPoint(0, 14))
            painter.setPen(_paint(fg))
            painter.drawText(message_box, Qt.AlignmentFlag.AlignCenter, hint)
        else:
            painter.setPen(_paint(fg))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, "无法预览" if entry.message else "加载中")
            gallery.request_thumbnail(entry)
        extra = saved and outside(gallery, entry)
        if saved and not failed and not extra:
            mark = QRect(rect.right()-23, rect.top()+6, 17, 17)
            painter.setPen(QPen(_paint(PAPER), 1))
            painter.setBrush(_paint(SUCCESS))
            painter.drawEllipse(mark)
            icon("check", PAPER, 15).paint(painter, mark.adjusted(1, 1, -1, -1))
        if not (saved or empty) or failed or extra:
            state = "需重拍" if entry.state == "capture_failed" else STATES[entry.state]
            if extra:
                state = "目标外"
            if saved and not entry.passed:
                state = "质量不合格"
            if entry.state == "preparing" and rect.width() < 102:
                state = "检查中"
            caption = QRect(rect.x()+4, rect.y()+4, rect.width()-8, 20)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_paint(DANGER if failed else PROGRESS_BG))
            painter.drawRoundedRect(caption, 4, 4)
            painter.setPen(_paint(ON_PRIMARY if failed else PROGRESS_TEXT))
            painter.drawText(caption, Qt.AlignmentFlag.AlignCenter, state)
        painter.setPen(_paint(fg))
        count = len(gallery.variants(entry))
        text = entry.label
        if count > 1:
            text += f" +{count-1}"
        area = QRect(rect.left()+2, rect.bottom()-23, rect.width()-4, 21)
        if painter.fontMetrics().horizontalAdvance(text) > area.width():
            text = text.replace("Rep", "R").replace("  ", " ")
        painter.drawText(area, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class PhotoViewer(QDialog):
    def __init__(self, gallery):
        super().__init__(gallery, Qt.WindowType.Window)
        self.gallery = gallery
        self.setWindowTitle("照片预览")
        self.resize(860, 760)
        self.entry = None
        self.token = 0
        self._original = False
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        self.title = FittingLabel("", "name")
        self.title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.title.setMaximumWidth(490)
        self.retake_control = PhotoAction(self, root)
        row = QHBoxLayout()
        self.previous = QPushButton("上一张")
        self.next = QPushButton("下一张")
        self.versions = ChoiceBox()
        self.versions.setAccessibleName("照片版本")
        self.versions.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.versions.setMinimumContentsLength(5)
        self.versions.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.variant = ChoiceBox()
        self.variant.addItems(["主图", "原图 (_raw)"])
        self.variant.setAccessibleName("照片类型")
        self.fit = QPushButton("适应窗口")
        self.actual = QPushButton("原图 1:1")
        self.plus = QPushButton("放大")
        self.minus = QPushButton("缩小")
        for w in (self.previous, self.next, self.versions, self.variant):
            row.addWidget(w)
        row.addStretch()
        for w in (self.fit, self.actual, self.plus, self.minus):
            row.addWidget(w)
        root.addLayout(row)
        self.scene = QGraphicsScene(self)
        self.item = QGraphicsPixmapItem()
        self.scene.addItem(self.item)
        self.view = PhotoView(self.scene)
        canvas(self.view)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        root.addWidget(self.view)
        self.previous.clicked.connect(lambda: self.navigate(-1))
        self.next.clicked.connect(lambda: self.navigate(1))
        self.variant.currentIndexChanged.connect(lambda: self.load(False))
        self.versions.currentIndexChanged.connect(self.choose_version)
        self.fit.clicked.connect(self.fit_image)
        self.actual.clicked.connect(lambda: self.load(True))
        self.plus.clicked.connect(lambda: self.view.zoom(1.25))
        self.minus.clicked.connect(lambda: self.view.zoom(0.8))
        # 子窗口截获空格，绝不把浏览动作路由到采集快捷键。
        self.space = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
        self.space.activated.connect(lambda: None)

    def open_entry(self, entry):
        self.retake_control.opened()
        self.entry = entry
        self.versions.blockSignals(True)
        self.versions.clear()
        for version in self.gallery.variants(entry):
            self.versions.addItem(
                version.path.name if version.path else version.label, version.key
            )
        self.versions.setCurrentIndex(max(0, self.versions.findData(entry.key)))
        self.versions.blockSignals(False)
        self.versions.setVisible(self.versions.count() > 1)
        can_move = sum(bool(e.path) for e in self.gallery.model.entries) > 1
        self.previous.setEnabled(can_move)
        self.next.setEnabled(can_move)
        self.variant.blockSignals(True)
        self.variant.setCurrentIndex(0)
        self.variant.setEnabled(entry.raw_path is not None)
        self.variant.blockSignals(False)
        self.load(False)
        self.show()
        self.raise_()
        self.activateWindow()
        self.view.setFocus()

    def choose_version(self, index):
        key = self.versions.itemData(index)
        if key in self.gallery.entries:
            self.entry = self.gallery.entries[key]
            self.variant.setEnabled(self.entry.raw_path is not None)
            if self.entry.raw_path is None:
                self.variant.setCurrentIndex(0)
            self.load(False)

    def navigate(self, offset):
        entries = [e for e in self.gallery.model.entries if e.path is not None]
        if not entries or self.entry is None:
            return
        current = next(
            (
                i
                for i, e in enumerate(entries)
                if (e.rep, e.side) == (self.entry.rep, self.entry.side)
            ),
            0,
        )
        self.open_entry(entries[(current + offset) % len(entries)])

    def load(self, original=False):
        e = self.entry
        if e is None:
            return
        self.token += 1
        self._original = original
        self.retake_control.loading()
        raw = bool(self.variant.currentIndex())
        path = e.raw_path if raw else e.path
        saved = e.state in ("saved", "history")
        self.actual.setEnabled(saved)
        self.variant.setVisible(bool(e.raw_path))
        self.describe("正在加载")
        thumb = self.gallery.cache.get(e.key + (":raw" if raw else ""))
        if thumb is not None:
            self.show_image(thumb)
        self.gallery.request_load(
            (
                self.gallery.generation,
                self.token,
                "viewer",
                (e.key, path, raw, 0 if original and saved else 2048),
            ),
            priority=True,
        )

    def describe(self, status=""):
        e = self.entry
        path = e.raw_path if self.variant.currentIndex() else e.path
        ref = self.gallery.prefix
        tab = self.retake_control.tab
        info = tab._qr_info if tab else None
        if not info and tab and tab.auto.last_manual:
            info = tab.auto.last_manual[0]
        if info and info.planting_entry_id == self.gallery.planting_entry_id:
            ref = f"{info.global_material['name'] or info.accession_no}    第 {info.row_no} 行"
        label = f"{e.label}    {ref}"
        if e.state not in ("saved", "history"):
            label += f"    {STATES[e.state]}"
        if status:
            label += f"    {status}"
        self.title.setText(label)
        self.info.set_details((("状态", STATES[e.state]), ("质检", e.quality),
                               ("文件", path), ("备注", e.message)))

    def show_image(self, image):
        self.item.setPixmap(QPixmap.fromImage(image))
        self.scene.setSceneRect(self.item.boundingRect())
        if self._original:
            self.view.actual_pixels()
        else:
            self.fit_image()

    def fit_image(self):
        self.view.fit_photo()

    def closeEvent(self, event):
        self.token += 1
        self.item.setPixmap(QPixmap())
        super().closeEvent(event)


class PhotoGallery(QWidget):
    load_requested = pyqtSignal(object)
    retry_requested = pyqtSignal(str)

    def __init__(self, pipeline, parent=None):
        super().__init__(parent)
        self.pipeline = pipeline
        self.prefix = ""
        self.planting_entry_id = None
        self.folder = None
        self.mode = "wheat"
        self.ext = "png"
        self.total = 0
        self.generation = 0
        self._event_sequence = 0
        self.current = (None, "")
        self.entries: dict[str, PhotoEntry] = {}
        self.cache = ThumbnailCache()
        self._requested = set()
        self._load_queue = []
        self._loading = False
        self._closed = False
        self._follow = True
        self._complete = False
        self.setObjectName("gallery")
        self.setMinimumWidth(194)
        self.setMaximumWidth(360)
        self._expanded_width = 260
        self._outer = root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(6)
        row = QHBoxLayout()
        row.setContentsMargins(4, 0, 0, 0)
        self.heading = label("本行照片", "section")
        row.addWidget(self.heading, 1)
        self.collapse = button("", symbol="panel", role="tool", tip="收起照片栏")
        self.locate = button("", symbol="locate", role="tool", tip="定位当前")
        self.refresh = button("", symbol="refresh", role="tool", tip="刷新照片")
        self.retry = button("重试保存", role="primary")
        self.retry.setEnabled(False)
        self.retry.hide()
        row.setSpacing(1)
        for control in (self.locate, self.refresh, self.collapse):
            row.addWidget(control)
        root.addLayout(row)
        self.heading.setToolTip("核对挂牌后显示本行照片")
        self.list = PositionList(self)
        self.model = PhotoListModel(self)
        self.list.setModel(self.model)
        self.list.setItemDelegate(PhotoDelegate(self.list))
        self.list.setMouseTracking(True)
        root.addWidget(self.list, 1)
        self.summary = label("", "note")
        self.summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.summary.setMinimumHeight(22)
        self.summary.hide()
        root.addWidget(self.summary)
        root.addWidget(self.retry)
        self.list.verticalScrollBar().sliderPressed.connect(self._stop_follow)
        self.list.verticalScrollBar().actionTriggered.connect(lambda _: self._stop_follow())
        self.open_selected = QShortcut(QKeySequence(Qt.Key.Key_Return), self.list)
        self.open_selected.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.open_selected.activated.connect(lambda: self._clicked(self.list.currentIndex()))
        self.viewer = PhotoViewer(self)
        self.list.clicked.connect(self._clicked)
        self.locate.clicked.connect(self.locate_current)
        self.refresh.clicked.connect(self.scan)
        self.retry.clicked.connect(self.retry_selected)
        self.collapse.clicked.connect(self.toggle_collapsed)
        self._thread = QThread(self)
        self._loader = _Loader(pipeline)
        self._loader.moveToThread(self._thread)
        self.load_requested.connect(self._loader.run)
        self._loader.finished.connect(self._loaded)
        self._thread.finished.connect(self._loader.deleteLater)
        self._thread.start(QThread.Priority.LowPriority)

    def _stop_follow(self):
        self._follow = False

    def toggle_collapsed(self):
        collapsed = not self.list.isHidden()
        host = self.parentWidget()
        splitter = host.parentWidget() if host is not None and not isinstance(host, QSplitter) else host
        if collapsed:
            self._expanded_width = self.width()
        for obj in (self.heading, self.list, self.locate, self.refresh):
            obj.setVisible(not collapsed)
        self.summary.setVisible(not collapsed and bool(self.summary.text()))
        self.retry.setVisible(not collapsed and self.retry.isEnabled())
        tip = "展开照片栏" if collapsed else "收起照片栏"
        self.collapse.setToolTip(tip)
        self.collapse.setAccessibleName(tip)
        set_symbol(self.collapse, "pictures" if collapsed else "panel")
        self.setMinimumWidth(44 if collapsed else 194)
        self.setMaximumWidth(44 if collapsed else 360)
        self.setMaximumHeight(54 if collapsed else 16777215)
        self._outer.setContentsMargins(4 if collapsed else 12, 12, 4 if collapsed else 12, 10)
        if isinstance(splitter, QSplitter):
            if host is not splitter:
                host.layout().activate()
                host.setMinimumWidth(self.minimumWidth())
                host.setMaximumWidth(self.maximumWidth())
            width = 44 if collapsed else self._expanded_width
            splitter.setSizes([width, max(1, splitter.width() - width)])
        if not collapsed:
            QTimer.singleShot(0, self.list.fit_positions)
            QTimer.singleShot(0, self.locate_current)

    def set_context(self, folder, prefix, mode, total=0, ext="png", *, planting_entry_id=None):
        if not prefix or folder is None:
            return  # 完成后的自动清空前缀保留刚拍完的照片。
        context = (Path(folder), prefix, mode, planting_entry_id)
        if (
            context == (self.folder, self.prefix, self.mode, self.planting_entry_id)
            and total == self.total
            and ext.lower() == self.ext
        ):
            return
        if context != (self.folder, self.prefix, self.mode, self.planting_entry_id):
            self.generation += 1
            self.entries.clear()
            self.cache.clear()
            self._requested.clear()
            self._load_queue.clear()
            self.viewer.close()
            self.viewer.token += 1
            self.viewer.item.setPixmap(QPixmap())
            self._follow = True
            self._complete = False
            self.folder, self.prefix, self.mode, self.planting_entry_id = context
        self.total, self.ext = total, ext.lower()
        self.rebuild()
        self.scan()

    def mark_complete(self, complete=True):
        self._complete = complete
        self.rebuild()

    def scan(self):
        if self.folder and self.prefix and not self._closed:
            self.request_load(
                (self.generation, "scan", "scan", (self.folder, self.prefix))
            )

    def request_load(self, request, priority=False):
        if self._closed:
            return
        if request not in self._load_queue:
            if priority:
                self._load_queue.insert(0, request)
            else:
                self._load_queue.append(request)
        self._dispatch()

    def _dispatch(self):
        if not self._loading and self._load_queue and not self._closed:
            request = self._load_queue.pop(0)
            self._loading = True
            self.load_requested.emit(request)

    def variants(self, entry):
        found = [
            e
            for e in self.entries.values()
            if (e.rep, e.side or "") == (entry.rep, entry.side or "")
        ]
        return sorted(
            found,
            key=lambda e: (
                e.state != "history",
                e.sequence,
                e.path is not None and e.path.suffix.lower() == "." + self.ext,
                e.modified,
            ),
            reverse=True,
        ) or [entry]

    def rebuild(self):
        groups = {}
        for e in self.entries.values():
            groups.setdefault((e.rep, e.side or ""), e)
        sides = ("front", "side") if self.mode == "wheat" else ("",)
        for rep in range(1, self.total + 1):
            for side in sides:
                groups.setdefault(
                    (rep, side),
                    PhotoEntry(f"missing:{rep}:{side}", None, rep, side, "missing"),
                )
        entries = [
            self.variants(e)[0]
            for _, e in sorted(
                groups.items(),
                key=lambda x: (x[0][0] or 10**9, x[0][1] == "side", x[0][1]),
            )
        ]
        position = self.list.verticalScrollBar().value()
        self.model.replace_entries(entries)
        if not self._follow:
            self.list.verticalScrollBar().setValue(position)
        # 重拍期间原图仍有效。一张照片的不同尝试只计算一个已保存位置。
        saved = len({(e.rep, e.side or "") for e in self.entries.values()
                     if e.state in ("saved", "history") and (not self.total or (e.rep or 0) <= self.total)})
        pending = sum(
            e.state in ("preparing", "quality", "queued", "saving")
            for e in self.entries.values()
        )
        failed = sum(
            e.state in ("failed", "capture_failed") for e in self.entries.values()
        )
        self.heading.setText("已拍完" if self._complete else "本行照片")
        self.heading.setToolTip(
            f"{self.prefix}\n已保存 {saved} 张，待保存 {pending} 张，失败 {failed} 张\n点击照片可查看或选择重拍本张"
            if self.prefix else "核对挂牌后显示本行照片"
        )
        # 写盘时不改变列表高度，避免连续抓拍时整列照片跳动。
        self.summary.setText(f"{failed} 张未保存" if failed else "")
        self.summary.setVisible(bool(failed) and not self.list.isHidden())
        themed(self.summary, f"color: {ERROR};")
        retryable = any(e.state == "failed" for e in self.entries.values())
        self.retry.setEnabled(retryable)
        if retryable and self.list.isHidden():
            self.toggle_collapsed()
        self.retry.setVisible(retryable)
        self.list.fit_positions()

    def update_event(self, event: CaptureEvent):
        if (
            self.folder != event.path.parent
            or self.prefix != (event.metadata.filename_prefix or event.metadata.accession_no)
            or (self.planting_entry_id is not None and (event.metadata.planting or {}).get("planting_entry_id") != self.planting_entry_id)
        ):
            return
        if event.state == "capture_failed" and event.path.is_file():
            # 未通过快门/质量核验的重拍没有改动原图，照片栏仍展示磁盘上的版本。
            self.entries.pop(event.id, None)
            self.rebuild()
            self.scan()
            return
        # 同路径历史项/旧重拍项不再重复计数，当前尝试拥有该位置。
        for key, e in list(self.entries.items()):
            if e.path == event.path and key != event.id:
                if e.state == "history" and event.state == "saved":
                    del self.entries[key]
        existing = self.entries.get(event.id)
        modified = existing.modified if existing else time.time()
        if existing:
            sequence = existing.sequence
        else:
            self._event_sequence += 1
            sequence = self._event_sequence
        for key, entry in list(self.entries.items()):
            if (
                entry.path == event.path
                and key != event.id
                and entry.sequence < sequence
                and (entry.state == "capture_failed" or (entry.state == "saved" and event.state == "saved"))
            ):
                del self.entries[key]
                if self.viewer.entry and self.viewer.entry.key == key:
                    self.viewer.close()
        self.entries[event.id] = PhotoEntry(
            event.id,
            event.path,
            event.metadata.rep,
            event.metadata.side,
            event.state,
            event.raw_path,
            event.score,
            event.passed,
            event.message,
            modified,
            sequence,
        )
        for key, arr in (
            (event.id, event.thumbnail),
            (event.id + ":raw", event.raw_thumbnail),
        ):
            if arr is not None:
                image = qimage(arr)
                self.cache.put(key, image, image.sizeInBytes())
        self.rebuild()
        if self._follow:
            for row, e in enumerate(self.model.entries):
                if e.key == event.id:
                    self.list.scrollTo(
                        self.model.index(row), QListView.ScrollHint.EnsureVisible
                    )
                    break
        if (
            self.viewer.isVisible()
            and self.viewer.entry
            and self.viewer.entry.key == event.id
        ):
            self.viewer.entry = self.entries[event.id]
            if event.state == "saved":
                self.viewer.load(False)
                return
            self.viewer.actual.setEnabled(False)
            self.viewer.describe()

    def request_thumbnail(self, entry):
        if entry.path is None or entry.key in self._requested or self._closed:
            return
        self._requested.add(entry.key)
        generation = self.generation

        def when_laid_out():
            if generation != self.generation or self._closed:
                return
            row = next(
                (i for i, e in enumerate(self.model.entries) if e.key == entry.key), -1
            )
            if row < 0 or not self.list.visualRect(self.model.index(row)).intersects(
                self.list.viewport().rect()
            ):
                self._requested.discard(entry.key)
                return
            self.request_load(
                (generation, entry.key, "thumb", (entry.key, entry.path, False, 320))
            )

        QTimer.singleShot(0, when_laid_out)

    def _loaded(self, reply):
        generation, token, kind, result, error = reply
        self._loading = False
        if generation == self.generation and not self._closed:
            if kind == "scan":
                if error:
                    self.heading.setToolTip(error)
                else:
                    live_paths = {
                        e.path for e in self.entries.values() if e.state != "history"
                    }
                    self.entries = {
                        k: e for k, e in self.entries.items() if e.state != "history"
                    }
                    for p in result:
                        if p.path not in live_paths:
                            key = f"{p.path}@{p.modified}"
                            self.entries[key] = PhotoEntry(
                                key,
                                p.path,
                                p.rep,
                                p.side,
                                "history",
                                p.raw_path,
                                modified=p.modified,
                            )
                    self.rebuild()
            elif kind == "thumb":
                if result is not None:
                    self.cache.put(token, result, result.sizeInBytes())
                    self._requested.discard(token)
                elif token in self.entries:
                    self.entries[token].message = error
                if self.model.entries:
                    self.model.dataChanged.emit(
                        self.model.index(0),
                        self.model.index(len(self.model.entries) - 1),
                    )
            elif kind == "viewer" and token == self.viewer.token:
                self.viewer.retake_control.loaded(error)
                if result is not None:
                    self.viewer.show_image(result)
                if self.viewer.entry:
                    self.viewer.describe("原图 1:1" if self.viewer._original and not error else "")
        self._dispatch()

    def _clicked(self, index):
        if not index.isValid() or not (0 <= index.row() < len(self.model.entries)):
            return
        e = self.model.entries[index.row()]
        if e.path:
            self.viewer.open_entry(e)

    def retry_selected(self):
        index = self.list.currentIndex()
        e = self.model.entries[index.row()] if index.isValid() else None
        if e is None or e.state != "failed":
            e = next((e for e in self.entries.values() if e.state == "failed"), None)
        if e:
            self.retry_requested.emit(e.key)

    def locate_current(self, *, position=None):
        self._follow = True
        target = position or self.current
        for i, e in enumerate(self.model.entries):
            if (e.rep, e.side or "") == target:
                self.list.scrollTo(self.model.index(i))
                return
        if self.model.entries:
            self.list.scrollTo(self.model.index(len(self.model.entries) - 1))

    def shutdown(self):
        self._closed = True
        self._load_queue.clear()
        self.viewer.close()
        self._thread.quit()
        # 读盘最多只允许一个在途请求；窗口关闭期间保留线程对象直到结束。
        self._thread.wait()
