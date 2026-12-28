"""照片预览中的单张重拍入口。预览和选中均不能触发快门。"""
from __future__ import annotations

from PyQt6.QtCore import QObject, Qt, QTimer
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QGraphicsView, QHBoxLayout, QLabel, QPushButton

from core.retake_storage import Original
from core.spike_workflow import StepStatus
from .controls import InfoButton, button
from .style import ON_PRIMARY

HELP = "选中后回到取景区。按快门并保存成功后才会替换原图。"


def reset_gallery(gallery):
    """切换材料来源时同步清空两种布局，丢弃上一份的异步缩略图结果。"""
    gallery.generation += 1
    gallery.entries.clear()
    gallery.cache.clear()
    gallery._requested.clear()
    gallery._load_queue.clear()
    gallery.viewer.close()
    gallery.viewer.token += 1
    gallery.viewer.item.setPixmap(QPixmap())
    gallery._follow = True
    gallery._complete = False
    gallery.folder, gallery.prefix, gallery.planting_entry_id = None, "", None
    gallery.total = 0
    gallery.current = (None, "")


def outside(gallery, entry):
    return bool(gallery.total and entry.rep and entry.rep > gallery.total)


def photo_tip(gallery, entry):
    if outside(gallery, entry):
        return "原图已保留，不计入当前目标。增加 Rep 数后可重拍。"
    if entry.state in ("history", "saved"):
        return "点击查看或重拍本张"
    return ""


class PhotoView(QGraphicsView):
    """只在适应窗口模式下随提示行、标题和窗口尺寸重新布局。"""

    def __init__(self, scene):
        super().__init__(scene)
        self.setDragMode(self.DragMode.ScrollHandDrag)
        self._auto_fit = False
        # fitInView 可能改变滚动条。等布局结束后再适配，避免递归触发 resizeEvent。
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._refit)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._auto_fit:
            self._fit_timer.start(0)

    def _refit(self):
        if self._auto_fit and self.isVisible() and not self.sceneRect().isEmpty():
            self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def fit_photo(self):
        self._auto_fit = True
        self._refit()

    def actual_pixels(self):
        self._auto_fit = False
        self.resetTransform()

    def zoom(self, factor):
        self._auto_fit = False
        self.scale(factor, factor)


class PhotoAction(QObject):
    """使用照片打开时的文件版本，导航或选择版本后必须重新验证。"""

    def __init__(self, viewer, layout, *, classic=False):
        super().__init__(viewer)
        self.viewer = viewer
        self.tab = None
        self.ready = False
        self.original = None
        self.error = ""
        self.reset_session = None
        header = QHBoxLayout()
        if classic:
            header.addWidget(viewer.title, 1)
        else:
            viewer.info = InfoButton("照片信息", selectable=True)
            header.addWidget(viewer.title)
            header.addWidget(viewer.info)
            header.addStretch()
        viewer.retake = (QPushButton("重拍本张") if classic else
                         button("重拍本张", symbol="camera", color=ON_PRIMARY, role="primary"))
        viewer.retake.setMinimumHeight(36)
        viewer.retake.setAutoDefault(False)
        viewer.retake.setToolTip(HELP)
        viewer.retake.setEnabled(False)
        viewer.retake.clicked.connect(self.select)
        header.addWidget(viewer.retake)
        layout.addLayout(header)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        self.notice.hide()
        layout.addWidget(self.notice)
        viewer.finished.connect(self._closed)

    def opened(self):
        if self.tab is None:
            return
        if not self.viewer.isVisible():
            # 只在打开时约束窗口，给标题栏留空间。不会改动照片本身或干预手动缩放。
            screen = self.tab.window().screen()
            if screen:
                area = screen.availableGeometry()
                self.viewer.resize(min(self.viewer.width(), max(1, area.width() - 24)),
                                   min(self.viewer.height(), max(1, area.height() - 64)))
        panel = self.tab.spike_panel
        if panel.auto_reset_pending:
            self.reset_session = panel.workflow.session_id
            panel._reset_timer.stop()

    def _closed(self):
        if self.tab is None:
            return
        QTimer.singleShot(0, self.tab._restore_capture_focus)
        if self.reset_session is None:
            return
        panel = self.tab.spike_panel
        if (panel.workflow.session_id == self.reset_session and panel.workflow.is_complete()
                and not panel.automatic and not self.tab._shutting_down):
            panel._reset_timer.start(panel._AUTO_RESET_DELAY_MS)
        self.reset_session = None

    def loading(self):
        self.original = None
        self.error = ""
        self.notice.hide()
        self.viewer.retake.setEnabled(False)
        entry = self.viewer.entry
        if (entry and entry.path and entry.state in ("history", "saved")
                and not self.viewer.variant.currentIndex()):
            try:
                self.original = Original.inspect(entry.path)
            except (ValueError, OSError) as exc:
                self.error = str(exc)
        self.ready = False

    def loaded(self, error):
        if error:
            self.error = "照片加载失败，请刷新后重试"
        self.ready = True
        self.refresh()

    def problem(self):
        v, t = self.viewer, self.tab
        if t is None or not v.entry or not t.isVisible() or t._closing or t._shutting_down:
            return "请先回到对应的采集页"
        if self.error:
            return self.error
        if v.variant.currentIndex():
            return "请切回主图，再选择重拍"
        if v.entry.state not in ("history", "saved"):
            return "只能重拍已保存的照片"
        if not self.ready:
            return "正在读取照片"
        live = t.gallery.entries.get(v.entry.key)
        if not self.original or not live or live.path != self.original.path:
            return "照片已变化，请重新打开"
        if self.original.raw is not None and not (t.correction.enabled and t.cb_save_raw.isChecked()):
            return "此位置有未校正副本，请先启用平场校正和保存原图"
        if t._pending() or t._snap_in_flight or t.pipeline.has_failures:
            return "请先完成照片保存"
        if t._qr_request_pending or t.auto._inspection is not None:
            return "正在核对挂牌"
        if not live.rep or not 1 <= live.rep <= t.reps:
            return "此照片在当前 Rep 范围外，请先增加 Rep 数"
        return t.auto.retake_problem((live.rep, live.side or ""), live.path)

    def refresh(self):
        v = self.viewer
        if not v.isVisible() or v.entry is None:
            return
        self.opened()
        problem = self.problem()
        v.retake.setEnabled(not problem)
        tip = problem or HELP
        if tip != v.retake.toolTip():
            v.retake.setToolTip(tip)
        text = "" if not self.ready else problem
        if text != self.notice.text():
            self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def select(self):
        v, t = self.viewer, self.tab
        if not v.isVisible() or self.problem():
            self.refresh()
            return
        key = v.entry.rep, v.entry.side or ""
        try:
            if self.original != Original.inspect(self.original.path):
                raise ValueError("原图已变化，请关闭预览并重新核对")
            problem = t._source_problem()
            if problem:
                raise ValueError(problem)
            if t.spike_panel.workflow.active:
                t.auto.select_single(key, self.original)
                v.close()
            else:
                # 重新核对完成时保存的材料身份，不能从文件名反推身份。
                v.close()
                t.auto.reopen_manual(key, self.original)
        except (ValueError, OSError) as exc:
            if v.isVisible():
                self.error = str(exc)
                self.refresh()
            else:
                t.view.show_warning(str(exc), 6000)
            return
        t._restore_capture_focus()
        t._refresh_capture_capacity()


def retake_problem(tab, key, path, info, storage):
    """限制重拍只替换当前目录、田间行、Rep、视角、扩展名共同确定的主图。"""
    g = tab.gallery
    if (not info or not storage or g.planting_entry_id != getattr(info, "planting_entry_id", None)
            or g.prefix != storage.prefix or g.folder != storage.folder or tab.mode != g.mode
            or tab._save_dir != storage.folder or storage.photo_path(*key) != path):
        return "请重新核对材料和照片目录"
    if (key[1] not in tab.spike_panel._side_keys
            or (tab._device and tab._person != info.photographer)):
        return "请核对拍摄人和照片位置"
    wf = tab.spike_panel.workflow
    if wf.active:
        if not tab._has_capture_identity() or wf.prefix != storage.prefix:
            return "请先核对照片所属的材料"
        step = next((s for s in wf.steps() if (s.rep, s.side) == key), None)
        if step is None or step.status not in (StepStatus.PASSED, StepStatus.SKIPPED):
            return "请选择当前行已保存的位置"
    return ""
