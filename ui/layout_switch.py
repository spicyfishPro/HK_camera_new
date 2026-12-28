"""在原窗口内更换控件树。相机、取流线程、识别器、工作流和保存队列保持原对象。"""
from __future__ import annotations

from PyQt6.QtCore import QSignalBlocker, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QButtonGroup, QLayout, QListWidgetItem, QWidget

from .classic.photo_gallery import PhotoEntry as ClassicEntry
from .classic.tag_source_bar import TagSourceBar as ClassicSource
from .photo_gallery import PhotoEntry
from .tag_source_bar import TagSourceBar


def blocked(window):
    """跨布局需要换掉输入控件和照片栏，避免在交互或写入尚未结束时拆除它们。"""
    pages = (window.wheat_tab, window.grain_tab)
    if window.handoff.active or any(p._closing or p._shutting_down for p in pages):
        return "相机正在切换或软件正在关闭，请稍后再试"
    if window.pipeline.has_failures:
        return "请先重试保存失败的照片，再切换布局"
    if window.pipeline.pending_count or any(p._snap_in_flight or p._pending() for p in pages):
        return "正在拍摄或保存，请等照片保存后再切换布局"
    if QApplication.activeModalWidget() or any(p.gallery.viewer.isVisible() for p in pages):
        return "请先关闭当前对话框或照片预览"
    reg = window.tag_source.registration
    if reg and reg._query is not None:
        return "正在核对拍摄人，请稍后再切换布局"
    if any(p._qr_request_pending or p.auto._inspection is not None
           or p.spike_panel._reset_timer.isActive() for p in pages):
        return "正在核对挂牌或重置本行，请稍后再切换布局"
    return ""


def _source(previous, classic, reporter):
    # 复用已经选择并核对过的数据库对象和身份。不重新联网，不触发换人、换库或重置。
    source = (ClassicSource if classic else TagSourceBar)(previous.directory, reporter=reporter)
    with QSignalBlocker(source.source):
        source.source.setCurrentIndex(previous.source.currentIndex())
    for control in source.local_controls:
        control.setVisible(source.offline)
    if source.offline:
        source._set_database(previous.database, previous.error)
        source.photographer.setCurrentIndex(previous.photographer.currentIndex())
    if source.registration:
        before, after = previous.registration, source.registration
        after.name.setText(before.name.text())
        if before.person is not None:
            after.display_person(before.person)
    return source


def _gallery(previous, current, classic):
    entry_type = ClassicEntry if classic else PhotoEntry
    for field in ("folder", "prefix", "mode", "planting_entry_id", "total", "ext",
                  "current", "_event_sequence", "_complete", "_follow", "cache"):
        setattr(current, field, getattr(previous, field))
    current.entries = {k: entry_type(**vars(v)) for k, v in previous.entries.items()}
    current.rebuild()
    if previous._loading or previous._load_queue:
        current.scan()


def _panel(previous, current):
    # 切换界面不等于启动采集。不可重新扫盘、改变原先的覆盖确认或开启另一轮。
    current.workflow = previous.workflow
    current.automatic = previous.automatic
    current.custom = previous.custom
    current.locked = previous.locked
    current._completion_announced = previous._completion_announced
    current.btn_start.setVisible(not current.automatic)
    current._disk_checker = None
    if current.workflow.active:
        current._rebuild_grid()
    if previous.lbl_collision.text() and not current.workflow.is_complete():
        current._show_collision(previous.lbl_collision.text(), ok=True)
    current._refresh()
    current._disk_checker = previous._disk_checker


class _Page:
    """先在隐藏容器里准备替换内容。全部准备好前，旧控件仍可恢复。"""

    def __init__(self, page):
        self.page = page
        self.host = QWidget()
        self.old = {key: value for key, value in vars(page).items()
                    if isinstance(value, (QWidget, QButtonGroup, QLayout))}
        self.was_classic = page.classic
        self.resized = getattr(page, "_gallery_resized", False)

    def prepare(self, classic):
        p, old = self.page, self.old
        p.classic = classic
        p._build_ui(self.host)
        # 在绑定输入信号前回填，避免修改相机参数、触发抓拍、查库或重复登记。
        for field in ("sp_exposure", "sp_gain", "sp_wb_r", "sp_wb_g", "sp_wb_b",
                      "sp_brightness", "sp_gamma", "sp_saturation", "sp_contrast",
                      "sp_sharpness", "sp_brisque_threshold", "sp_planting_year"):
            control = getattr(p, field)
            with QSignalBlocker(control):
                control.setRange(old[field].minimum(), old[field].maximum())
                control.setValue(old[field].value())
                control.setEnabled(old[field].isEnabled())
        for field in ("cb_wb", "cb_rotate", "cb_format"):
            control = getattr(p, field)
            with QSignalBlocker(control):
                control.setCurrentText(old[field].currentText())
        for field in ("cb_sound", "cb_save_raw", "cb_ffc_enable"):
            getattr(p, field).setChecked(old[field].isChecked())
        for field in ("lbl_pixel", "lbl_fps", "lbl_brisque_last", "lbl_brisque_stats", "btn_stream"):
            getattr(p, field).setText(old[field].text())
        p.cb_planting_location.setEditText(old["cb_planting_location"].currentText())
        p.le_prefix.setText(old["le_prefix"].text())
        p.le_population.setText(old["le_population"].text())
        p.le_bearer_key.setText(old["le_bearer_key"].text())
        if p.custom_mode:
            p.btn_prefix_custom.setChecked(True)
        elif p.auto.enabled:
            p.btn_prefix_qr.setChecked(True)
        if p._save_dir:
            p.lbl_save_dir.setText(str(p._save_dir))
            p.lbl_save_dir.setToolTip(str(p._save_dir))
            if classic and p._picked_directory:
                p.lbl_save_dir.setStyleSheet("color: #d8d8d8;")
        if p.capture_info is None:
            p._draw_empty_identity()
        else:
            p._draw_identity(p.capture_info)
        for i in range(old["lst_devices"].count()):
            p.lst_devices.addItem(QListWidgetItem(old["lst_devices"].item(i)))
        p.lst_devices.setCurrentRow(old["lst_devices"].currentRow())
        if p._connected_info:
            p._fill_device_info(p._connected_info)
        p.param_tabs.setCurrentIndex(min(1, old["param_tabs"].currentIndex()))
        _panel(old["spike_panel"], p.spike_panel)
        _gallery(old["gallery"], p.gallery, classic)
        if p._latest_preview_bgr is not None:
            p.view.set_bgr(p._latest_preview_bgr)
        previous = old["view"]
        if not previous._overlay.isHidden() and previous._overlay_timer.isActive():
            p.view.show_warning(previous._overlay.text(), max(1, previous._overlay_timer.remainingTime()))
        p._bind_signals()
        p.view.display_cleared.connect(p._on_preview_cleared)

    def discard(self):
        p = self.page
        if p.gallery is not self.old["gallery"]:
            p.gallery.shutdown()
        for key, val in list(vars(p).items()):
            if isinstance(val, (QWidget, QButtonGroup, QLayout)) and key not in self.old:
                delattr(p, key)
        for key, val in self.old.items():
            setattr(p, key, val)
        p.classic = self.was_classic
        p._gallery_resized = self.resized
        self.host.deleteLater()

    def activate(self):
        p = self.page
        self.old["gallery"].shutdown()
        # setLayout 会转移所有权。退下的控件保持在不可见容器中直到本轮事件处理结束。
        retired = QWidget(p)
        retired.hide()
        for key, control in self.old.items():
            control.blockSignals(True)
            if getattr(p, key, None) is control:
                delattr(p, key)
        retired.setLayout(p.layout())
        p.setLayout(self.host.layout())
        self.host.deleteLater()
        retired.deleteLater()
        p.auto.bind_view()
        if not p.classic:
            p._size_rail(p.size())
        if hasattr(p, "_last_score_passed"):
            if p.classic and p.param_tabs.currentIndex() == 0:
                # 原版在隐藏的图像处理页首次评分时切换字号。等到显示该页时
                # 再回填颜色，保留相机参数栏首次排版及原有的滚动范围。
                p.param_tabs.currentChanged.connect(
                    p._refresh_score_color, Qt.ConnectionType.SingleShotConnection)
            else:
                p._refresh_score_color()
        p._update_button_states()
        p._refresh_ffc_status()
        p._refresh_wb_preset_label()
        p._update_prefix_source_controls()
        p._refresh_sync_status()
        p.auto.render()
        p._refresh_capture_capacity()
        if p._latest_preview_bgr is not None:
            QTimer.singleShot(0, p.view.fit_to_window)


def change_layout(window):
    old_source = window.tag_source
    focus = QApplication.focusWidget()
    editing_name = old_source.registration and focus is old_source.registration.name
    editing = next(((p, name) for p in (window.wheat_tab, window.grain_tab)
                    for name in ("le_prefix", "le_population", "le_bearer_key") if getattr(p, name) is focus), None)
    source = _source(old_source, window.classic, window.reporter)
    staged = []
    try:
        for page in (window.wheat_tab, window.grain_tab):
            staged.append(_Page(page))
            staged[-1].prepare(window.classic)
    except Exception:
        for item in staged:
            item.discard()
        source.deleteLater()
        raise
    old_source.blockSignals(True)
    window._make_header(source)
    source.show()
    old_source.deleteLater()
    if not window.classic:
        window.brand.setVisible(window.width() >= 1320)
        source.set_compact(window.width() < 1320)
    # 保留正在运行的更新控制器和可见消息，只切换状态栏的排版。
    bar = window.statusBar()
    left, right = bar.currentMessage(), window._right_status.text()
    check = window.updates.button
    bar.removeWidget(check)
    check.setParent(window)
    window._make_status_bar()
    window.statusBar().addPermanentWidget(check)
    check.show()
    window.statusBar().showMessage(left)
    window.set_right_status(right)
    for item in staged:
        item.activate()
    window._refresh_tag_lock()
    if editing_name:
        source.registration.name.setFocus()
    elif editing:
        getattr(*editing).setFocus()
    else:
        window.tabs.currentWidget().view.setFocus()
