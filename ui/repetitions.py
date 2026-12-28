"""分别记忆麦穗、籽粒的目标。只在用户确认当前行或成功保存照片时同步。"""
from __future__ import annotations

import sqlite3

from PyQt6.QtCore import Qt, QSignalBlocker, QTimer
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)

from core.device_auth import DeviceError
from core.spike_workflow import MAX_REPS, validate_reps
from .controls import button, label
from .style import ACTIVE_TEXT, PROGRESS_BG, PROGRESS_TEXT, themed

DEFAULTS = {"wheat": 5, "grain": 3}
KINDS = {"wheat": "麦穗", "grain": "籽粒"}
COLUMNS = 5


def key(mode, *, custom=False):
    return f"capture/{mode}/custom_reps" if custom else f"capture/{mode}/reps"


def preferred_reps(mode, settings, *, custom=False):
    return stored_reps(mode, settings, custom=custom) or DEFAULTS[mode]


def stored_reps(mode, settings, *, custom=False):
    """没有主动设置过时，网站沿用原有的查询或批次默认值。"""
    if settings is None:
        return None
    value = settings.value(key(mode, custom=custom), None)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 2:
        value = int(value)
    try:
        return validate_reps(value)
    except ValueError:
        return None


def add_positions(layout, grid, count):
    """少量位置沿用原对话框，更多位置只滚动复选框，保留固定的确认和取消按钮。"""
    if count <= 6:
        layout.addLayout(grid)
        return
    scroll = QScrollArea()
    scroll.setAccessibleName("可重拍的位置")
    scroll.setWidgetResizable(True)
    scroll.setFixedHeight(226)
    grid.setContentsMargins(6, 6, 6, 6)
    inner = QWidget()
    inner.setLayout(grid)
    scroll.setWidget(inner)
    layout.addWidget(scroll)


class RepInput(QLineEdit):
    """完整校验输入，不能把超出上限的 21 悄悄接受为 2。"""

    def value(self):
        text = self.text().strip()
        if text.isascii() and text.isdecimal() and len(text) <= 2:
            n = int(text)
            if 1 <= n <= MAX_REPS:
                return n
        return None

    def step(self, delta):
        n = self.value()
        if n is not None and 1 <= n + delta <= MAX_REPS:
            self.setText(str(n + delta))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.step(1 if event.key() == Qt.Key.Key_Up else -1)
            return
        super().keyPressEvent(event)


class RepDialog(QDialog):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.mode = tab.mode
        self.setWindowTitle("修改 Rep 数")
        self.setMinimumWidth(440)
        self.setMaximumWidth(480)
        self.setSizeGripEnabled(False)
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 22)
        root.setSpacing(15)

        title = QLabel(f"{KINDS[self.mode]}采样")
        title.setStyleSheet("font-size:20px;font-weight:600;")
        root.addWidget(title)
        row = QHBoxLayout()
        row.setSpacing(6)
        caption = QLabel("每份材料 Rep 数" if tab.custom_mode else "每行 Rep 数")
        column = QVBoxLayout()
        column.setSpacing(2)
        column.addWidget(caption)
        column.addWidget(label(f"可设为 1–{MAX_REPS}", "muted"))
        row.addLayout(column)
        row.addStretch()
        self.minus = QPushButton("−")
        self.plus = QPushButton("+")
        self.amount = RepInput(str(tab.reps))
        self.amount.setAccessibleName(caption.text())
        self.amount.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.amount.setFixedSize(74, 44)
        self.amount.setStyleSheet("font-size:22px;padding:1px 3px;font-weight:600;")
        caption.setBuddy(self.amount)
        for control, action, title_text in (
                (self.minus, lambda: self.amount.step(-1), "减少 1 Rep"),
                (self.plus, lambda: self.amount.step(1), "增加 1 Rep")):
            control.setFixedSize(44, 44)
            control.setStyleSheet("font-size:21px;padding:1px;")
            control.setAccessibleName(title_text)
            control.setToolTip(title_text)
            control.setAutoRepeat(True)
            control.setAutoDefault(False)
            control.clicked.connect(action)
        for control in (self.minus, self.amount, self.plus):
            row.addWidget(control)
        root.addLayout(row)

        self.summary = QLabel()
        if not tab.classic:
            themed(self.summary, f"color:{ACTIVE_TEXT};font-size:16px;font-weight:600;")
        else:
            self.summary.setStyleSheet("font-size:16px;font-weight:600;")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        active = tab.spike_panel.workflow.active
        if tab.custom_mode:
            scope = "仅用于本机的自定义材料，不改变挂牌采集的 Rep 数和网站目标。"
        elif tab._device and active and tab._qr_info:
            row = tab._qr_info
            unit = f"位置 {row.row_no}" if row.source_reference.get("kind") == "external" else f"第 {row.row_no} 行"
            scope = f"{unit}（{row.code}）同步到网站，后续行随首张照片同步。"
        elif tab._device:
            scope = "从下一行生效，网站在收到首张照片的记录后更新目标。"
        else:
            scope = "仅调整本机采集。" + ("当前行和后续各行均生效。" if active else "从下一行开始生效。")
        self.scope = label(scope, "muted")
        self.scope.setWordWrap(True)
        root.addWidget(self.scope)
        self.note = QLabel()
        self.note.setWordWrap(True)
        if not tab.classic:
            themed(self.note, f"color:{PROGRESS_TEXT};background:{PROGRESS_BG};border-radius:6px;padding:10px;")
        else:
            self.note.setStyleSheet("color:#ffce85;")
        root.addWidget(self.note)
        buttons = QHBoxLayout()
        self.restore = button("恢复默认", role="link")
        self.restore.setToolTip(f"恢复为 {DEFAULTS[self.mode]} Rep")
        self.restore.clicked.connect(lambda: self.amount.setText(str(DEFAULTS[self.mode])))
        self.restore.setAutoDefault(False)
        buttons.addWidget(self.restore)
        buttons.addStretch()
        self.cancel = QPushButton("取消")
        self.cancel.setAutoDefault(False)
        self.cancel.clicked.connect(self.reject)
        self.apply = button("应用", role="primary")
        self.apply.setMinimumWidth(88)
        self.apply.setDefault(True)
        self.apply.clicked.connect(self.accept)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.apply)
        root.addLayout(buttons)
        self.amount.textChanged.connect(self._update_preview)
        self._update_preview()
        self.amount.setFocus()
        self.amount.selectAll()

    def _update_preview(self):
        n = self.amount.value()
        self.minus.setEnabled(n is not None and n > 1)
        self.plus.setEnabled(n is not None and n < MAX_REPS)
        self.apply.setEnabled(n is not None and n != self.tab.reps)
        self.restore.setEnabled(n != DEFAULTS[self.mode])
        if n is None:
            self.summary.setText(f"请输入 1 到 {MAX_REPS} 之间的整数")
            self.note.hide()
            return
        wheat = self.mode == "wheat"
        self.summary.setText(f"{n} 穗，正面和侧面各 1 张，共 {2*n} 张" if wheat
                             else f"{n} 次重复，每次 1 张，共 {n} 张")
        notes = []
        if n < self.tab.reps and self.tab.spike_panel.workflow.active:
            notes.append(f"Rep {n} 之后的照片仍会保留，不计入当前目标。")
        self.note.setText("\n".join(notes))
        self.note.setVisible(bool(notes))


def configure_panel(panel, total):
    """当前目标会随外观切换而保留。通过对话框确认后才更新输入框。"""
    total = validate_reps(total)
    panel.reps = total
    with QSignalBlocker(panel.sp_total):
        panel.sp_total.setRange(total, total)
    if hasattr(panel, "count"):
        panel.edit_reps.setText(f"{total} Rep")
    panel.edit_reps.setAccessibleName(f"修改 Rep 数，当前 {total}")
    panel.edit_reps.setToolTip("修改采样 Rep 数，范围 1 到 20")
    panel.request_refresh()
    if not panel.workflow.active:
        panel._refresh()


def edit_reps(tab):
    panel = tab.spike_panel
    if not can_edit(tab):
        return
    reset = panel.auto_reset_pending
    panel._reset_timer.stop()
    session = panel.workflow.session_id
    if tab.auto.enabled:
        # 模态对话框期间暂停识别。留下本行和照片，关闭后须重新识别挂牌。
        tab.auto.invalidate(keep_row=True)
    dialog = RepDialog(tab)
    try:
        if dialog.exec() and session == panel.workflow.session_id:
            if set_reps(tab, dialog.amount.value()):
                reset = False
    except (OSError, ValueError) as exc:
        tab.view.show_warning(f"未修改 Rep 数，{exc}", 6500)
    finally:
        dialog.deleteLater()
        if reset and panel.workflow.is_complete():
            panel._reset_timer.start(panel._AUTO_RESET_DELAY_MS)
        tab._restore_capture_focus()
        QTimer.singleShot(0, tab._restore_capture_focus)
        tab._refresh_capture_capacity()


def can_edit(tab):
    return not (tab._closing or tab._shutting_down or tab._snap_in_flight or tab._pending()
                or tab._qr_request_pending or tab.auto._inspection is not None
                or tab.spike_panel.workflow.retaking or tab.gallery.viewer.isVisible()
                or tab.pipeline.has_failures)


def set_reps(tab, total):
    validate_reps(total)
    if total == tab.reps:
        return False
    if not can_edit(tab):
        raise ValueError("请等当前拍摄、保存或重拍结束")
    panel = tab.spike_panel
    wf = panel.workflow
    if wf.active:
        storage = tab._row_storage
        if (not storage or storage.prefix != wf.prefix or storage.folder != tab._save_dir
                or not tab._has_capture_identity()):
            raise ValueError("请重新核对材料和保存目录")
        existing = storage.existing((r, s) for r in range(1, total + 1) for s in wf.sides)
        if tab._device and not tab.custom_mode:
            problem = tab._source_problem()
            if problem:
                raise ValueError(problem)
            wf.require_idle()
            try:
                tab.reporter.queue_rep_target(tab._qr_info, tab.mode, total)
            except DeviceError as exc:
                raise ValueError(str(exc)) from None
            except (OSError, sqlite3.Error) as exc:
                raise ValueError("无法把目标写入本地同步队列，请检查磁盘后重试") from exc
        wf.resize(total, existing)
        panel._reset_timer.stop()
        panel._completion_announced = wf.is_complete()
        panel.locked = bool(wf.saved_count and not wf.is_complete())
        panel._show_collision("", ok=True)
        panel._rebuild_grid()
    tab.reps = total
    if tab.custom_mode:
        tab._custom_reps = total
    else:
        tab._tag_reps = total
        tab._sync_rep_target = True
    tab.gallery.target = total
    configure_panel(panel, total)
    if wf.active:
        tab._sync_gallery_context()
        tab.gallery.mark_complete(wf.is_complete())
        tab._update_prefix_source_controls()
    tab.gallery.list.viewport().update()
    tab._refresh_capture_capacity()
    if wf.active:
        step = wf.current_step() or wf.steps()[-1]
        tab.gallery.locate_current(position=(step.rep, step.side))
    if tab._capture_preferences is not None:
        prefs = tab._capture_preferences
        prefs.setValue(key(tab.mode, custom=tab.custom_mode), total)
        prefs.sync()
        if prefs.status() != prefs.Status.NoError:
            tab._status("Rep 数已修改，本机无法记住该设置", side=True)
    return True
