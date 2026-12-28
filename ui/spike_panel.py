"""麦穗与籽粒共用的顺序采集进度。所有状态来自 SpikeWorkflow。"""
from __future__ import annotations

from typing import Callable, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QMessageBox, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from core.spike_workflow import SpikeWorkflow, StepStatus
from .repetitions import COLUMNS

from .controls import button, label, set_symbol
from .style import themed
from .style import (
    ACCENT, ACTIVE_TEXT, ERROR, ERROR_BG, MUTED, ON_PRIMARY, PRIMARY, PROGRESS, PROGRESS_BG,
    SUCCESS, SUCCESS_BG, SURFACE,
)

# 相机指向下一张，时钟表示待保存，对勾表示已保存或本地已有的照片。
_APPEARANCE = {
    StepStatus.PENDING: (SURFACE, MUTED, ""),
    StepStatus.CURRENT: (PRIMARY, ON_PRIMARY, "camera"),
    StepStatus.PASSED: (SUCCESS_BG, SUCCESS, "check"),
    StepStatus.SKIPPED: (SUCCESS_BG, SUCCESS, "check"),
    StepStatus.FAILED: (ERROR_BG, ERROR, "warn"),
    StepStatus.SAVING: (PROGRESS_BG, PROGRESS, "clock"),
    StepStatus.SAVE_FAILED: (ERROR_BG, ERROR, "warn"),
}

# 默认麦穗配置
WHEAT_SIDES = (("front", "正"), ("side", "侧"))
# 籽粒:单相位、无正反
GRAIN_SIDES = (("", ""),)


class _Position(QLabel):
    """进度仅供查看，单张重拍从照片预览进入。"""

    def __init__(self, rep, side, parent):
        super().__init__(parent)
        self.rep, self.side = rep, side
        self._state = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(27)

    def apply_status(self, status, tip):
        if self._state != status:
            self._state = status
            background, foreground, symbol = _APPEARANCE[status]
            themed(self, f"background:{background}; border-radius:5px;")
            set_symbol(self, symbol, foreground, 18)
        self.setToolTip(tip)
        self.setAccessibleName(tip.replace("\n", "，"))


class SpikePanel(QGroupBox):
    """采集工作流看板(麦穗/籽粒共用,由 sides 配置区分)。

    使用方式:
      panel = SpikePanel(title="籽粒工作流", sides=GRAIN_SIDES)
      panel.workflow_state_changed.connect(...)
      panel.apply_pass(score) / panel.apply_fail(score)
      panel.workflow   # 直接访问 SpikeWorkflow
    """

    workflow_state_changed = pyqtSignal(bool)
    workflow_completed = pyqtSignal()
    start_requested = pyqtSignal()

    _AUTO_RESET_DELAY_MS = 1500

    def __init__(self, title: str = "麦穗工作流",
                 sides: tuple = WHEAT_SIDES, default_reps: int = 5,
                 parent=None) -> None:
        super().__init__(parent)
        self._heading = title
        self.setStyleSheet("QGroupBox { border:none; margin:0; padding:0; }")
        self.workflow = SpikeWorkflow()
        self._side_keys: tuple[str, ...] = tuple(k for k, _ in sides)
        self._side_zh: dict[str, str] = {k: zh for k, zh in sides}
        self._single_side: bool = len(sides) == 1
        self.reps: int = default_reps

        self._cells: list[_Position] = []
        self._disk_checker: Optional[Callable[[int, str], bool]] = None
        self._prefix_clearer: Optional[Callable[[], None]] = None
        self._precheck: Optional[Callable[[], tuple[bool, str]]] = None
        self._start_busy: bool = False
        self._capture_busy = False
        self._shutter_ready = False
        self.automatic = False
        self.custom = False
        self.locked = False
        self._completion_announced = False
        self._reset_timer = QTimer(self)
        self._reset_timer.setSingleShot(True)
        self._reset_timer.timeout.connect(self._auto_reset_after_complete)

        self._build_ui()
        self._refresh()

    # ---------------- 外部注入 ----------------

    def set_prefix_clearer(self, clearer: Callable[[], None]) -> None:
        self._prefix_clearer = clearer

    def set_precheck(self, precheck: Callable[[], tuple[bool, str]]) -> None:
        self._precheck = precheck

    def set_disk_checker(self, checker: Optional[Callable[[int, str], bool]]) -> None:
        self._disk_checker = checker
        if self.workflow.active:
            self._refresh()

    def request_refresh(self) -> None:
        if self.workflow.active:
            self._refresh()

    def set_start_busy(self, busy: bool) -> None:
        """锁定/解锁启动阶段的配置控件。"""
        self._start_busy = bool(busy)
        self._refresh()

    @property
    def auto_reset_pending(self) -> bool:
        return self._reset_timer.isActive()

    def set_capture_busy(self, busy: bool) -> None:
        if self._capture_busy == busy:
            return
        self._capture_busy = busy
        self._refresh()

    def capture_result(self, session, capture_id, **kwargs) -> None:
        self.workflow.apply_capture_result(session, capture_id, **kwargs)
        self._refresh()
        if self.workflow.is_complete() and not self._capture_busy and not self._completion_announced:
            self._completion_announced = True
            self.workflow_completed.emit()
            if not self.automatic:
                self._reset_timer.start(self._AUTO_RESET_DELAY_MS)

    # ---------------- 显示辅助 ----------------

    def _side_text(self, side: str) -> str:
        """该相位的中文短标签;籽粒为空串。"""
        return self._side_zh.get(side, side)

    def _step_desc(self, rep: int, side: str) -> str:
        """'Rep3  正' / 籽粒 'Rep3'。"""
        zh = self._side_text(side)
        return f"Rep{rep}  {zh}" if zh else f"Rep{rep}"

    # ---------------- UI 构造 ----------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(7)
        header = QHBoxLayout()
        header.addWidget(label("拍摄进度", "section"))
        self.edit_reps = button(f"{self.reps} Rep", symbol="edit", role="link",
                                color=ACCENT, size=15, tip="修改采样 Rep 数，范围 1 到 20")
        self.edit_reps.setAccessibleName(f"修改 Rep 数，当前 {self.reps}")
        self.edit_reps.setStyleSheet("padding:1px 5px;min-height:22px;")
        header.addWidget(self.edit_reps)
        self.count = label("", "activeCount")
        self._has_saved = False
        header.addStretch()
        header.addWidget(self.count)
        root.addLayout(header)

        # 只有确认修改后才同步实际采样目标，起拍位置仍由续拍检查决定。
        self.sp_total = QSpinBox(self)
        self.sp_total.setRange(self.reps, self.reps)
        self.sp_total.hide()
        self.sp_start_rep = QSpinBox(self)
        self.sp_start_rep.setRange(1, 1)
        self.sp_start_rep.hide()
        self.cb_start_side: Optional[QComboBox] = None
        if not self._single_side:
            self.cb_start_side = QComboBox(self)
            for key, zh in self._side_zh.items():
                self.cb_start_side.addItem(zh, key)
            self.cb_start_side.hide()
        # 由 CaptureWidget 分别放在输入框和任务标题旁。
        self.btn_start = button("开始", role="primary", tip="查询挂牌并定位到首个未拍位置")
        self.btn_reset = button("重置", symbol="refresh", tip="结束当前行，已保存照片保留")
        self.btn_reset.setAccessibleName("重置当前行")

        # 网格容器。
        # 关键:垂直用 Fixed 策略且**绝不**手动 setFixedHeight ——
        # Fixed 策略让控件恒等于 sizeHint() 高度(由网格内容精确计算),
        # 子按钮永远落在容器内,不会溢出盖住下方 lbl_current。
        # 未启动时用 setVisible(False) 折叠(隐藏控件不占布局空间),
        # 而非把高度强设为 0 —— 后者会导致按钮溢出遮挡。
        self._grid_host = QWidget()
        self._grid_host.setSizePolicy(QSizePolicy.Policy.Preferred,
                                     QSizePolicy.Policy.Fixed)
        self._grid_layout = QGridLayout(self._grid_host)
        self._grid_layout.setContentsMargins(0, 2, 0, 2)
        self._grid_layout.setHorizontalSpacing(5)
        self._grid_layout.setVerticalSpacing(5)
        self._grid_host.setVisible(False)   # 未启动时隐藏,不占空间
        root.addWidget(self._grid_host)

        # 当前步状态
        self.lbl_current = label("")
        self.lbl_current.setWordWrap(True)
        root.addWidget(self.lbl_current)

        # 防覆盖提示行
        self.lbl_collision = label("")
        self.lbl_collision.setWordWrap(True)
        self.lbl_collision.setStyleSheet("font-size: 12px; font-weight: 600;")
        self.lbl_collision.hide()
        root.addWidget(self.lbl_collision)

        self.sp_total.valueChanged.connect(self._on_total_changed)
        self.btn_start.clicked.connect(self.start_requested.emit)
        self.btn_reset.clicked.connect(self._on_reset_clicked)

    def _on_total_changed(self, v: int) -> None:
        self.sp_start_rep.setRange(1, 1)

    # ---------------- 启动 / 重置 ----------------

    def positions(self):
        return [(rep, side) for rep in range(1, self.reps + 1) for side in self._side_keys]

    def start_with_prefix(self, prefix: str, *, checked=False, existing=None) -> bool:
        """使用已确定的品种前缀真正启动现有工作流。"""
        if not prefix or not prefix.strip():
            QMessageBox.warning(self, self._heading,
                                "请先扫码或输入挂牌号，确认田间行")
            return False
        if not checked and self._precheck is not None:
            ok, reason = self._precheck()
            if not ok:
                QMessageBox.warning(self, self._heading, reason or "未就绪,已取消开始")
                return False
        start_side = self._side_keys[0]
        try:
            self.workflow.start(
                prefix=prefix,
                total=self.reps,
                start_rep=1,
                start_side=start_side,
                sides=self._side_keys,
            )
        except Exception as e:
            QMessageBox.critical(self, self._heading, f"启动失败: {e}")
            return False
        # 扫盘:标绿已拍、CURRENT 跳到第一张未拍;判断是否整套已拍完整
        if existing is not None:
            self.workflow.resume_from_disk(lambda rep, side: (rep, side) in existing)
        elif self._disk_checker is not None:
            self.workflow.resume_from_disk(self._disk_checker)
        # 已有完整照片时保持只读。由状态栏提供明确的多选重拍入口。
        self._completion_announced = self.workflow.is_complete()
        self._reset_timer.stop()
        self._rebuild_grid()
        self.workflow_state_changed.emit(True)
        cur = self.workflow.current_step()
        done = sum(1 for s in self.workflow.steps() if s.status == StepStatus.SKIPPED)
        if done > 0 and cur is not None:
            self._show_collision(
                f"发现 {done} 张已拍照片，将从 {self._step_desc(cur.rep, cur.side)} 续拍。",
                ok=True,
            )
        else:
            self._show_collision("", ok=True)
        self._refresh()
        return True

    def _show_collision(self, text: str, ok: bool) -> None:
        if not text:
            self.lbl_collision.hide()
            self.lbl_collision.setText("")
            return
        color = ACTIVE_TEXT if ok else ERROR
        self.lbl_collision.setText(text)
        themed(self.lbl_collision,
            f"font-size: 12px; font-weight: 600; color: {color};"
        )
        self.lbl_collision.show()

    def _on_reset_clicked(self) -> None:
        if self._capture_busy:
            return
        if self.workflow.active and not self.workflow.is_complete() and (not self.automatic or self.locked):
            ok = QMessageBox.question(
                self, "确认", "已保存的照片会保留，日后可续拍。确定结束当前采集并重置？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ok != QMessageBox.StandardButton.Yes:
                return
        self.release()
        self.workflow_state_changed.emit(False)

    def _auto_reset_after_complete(self) -> None:
        if self._capture_busy:
            return
        was_active = self.workflow.active
        self.workflow.reset()
        self._completion_announced = False
        self._clear_grid()
        self._show_collision("", ok=True)
        self._refresh()
        if was_active:
            self.workflow_state_changed.emit(False)
        if self._prefix_clearer is not None:
            self._prefix_clearer()

    # ---------------- 外部驱动接口 ----------------

    def apply_pass(self, score: float) -> None:
        if not self.workflow.active:
            return
        has_next = self.workflow.on_pass(score)
        self._refresh()
        if not has_next:
            self.workflow_completed.emit()
            if not self.automatic:
                self._reset_timer.start(self._AUTO_RESET_DELAY_MS)

    def apply_fail(self, score: float) -> None:
        if not self.workflow.active:
            return
        self.workflow.on_fail(score)
        self._refresh()

    # ---------------- 网格构造 / 更新 ----------------

    def _clear_grid(self) -> None:
        while self._grid_layout.count():
            item = self._grid_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._cells = []
        self._grid_host.setVisible(False)   # 无网格时隐藏,不占空白

    def _rebuild_grid(self) -> None:
        """按 workflow.total 和 sides 重建网格(麦穗 2 行,籽粒 1 行)。"""
        self._clear_grid()
        total = self.workflow.total
        if total <= 0:
            return

        # 表头(R1, R2, ..., RN)。籽粒无行标签,角位也不留宽。
        col0 = 1 if not self._single_side else 0
        # 每组最多五个 Rep，保留正侧面配对，避免大目标撑宽左右栏。
        rows = len(self._side_keys) + 1
        bands = (total + COLUMNS - 1) // COLUMNS
        if not self._single_side:
            lbl_corner = QLabel("")
            lbl_corner.setFixedSize(34, 18)
            self._grid_layout.addWidget(lbl_corner, 0, 0)
        for c in range(total):
            lbl = QLabel(f"Rep {c + 1}")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            themed(lbl, f"color: {MUTED}; font-size: 12px;")
            lbl.setFixedHeight(18)
            self._grid_layout.addWidget(lbl, (c // COLUMNS) * rows, col0 + c % COLUMNS)

        # 行标签(麦穗:正/侧;籽粒:无)
        if not self._single_side:
            for group in range(bands):
                for row, key in enumerate(self._side_keys, start=1):
                    lbl = QLabel(self._side_zh.get(key, key) + "面")
                    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    themed(lbl, f"color: {MUTED}; font-size: 12px;")
                    lbl.setFixedWidth(34)
                    self._grid_layout.addWidget(lbl, group * rows + row, 0)

        # 单元格:与 workflow.steps() 顺序一致
        side_row = {key: i for i, key in enumerate(self._side_keys)}
        for step in self.workflow.steps():
            row = (side_row[step.side] + 1) if not self._single_side else 1
            group, offset = divmod(step.rep - 1, COLUMNS)
            row += group * rows
            col = offset + col0
            btn = _Position(step.rep, step.side, parent=self._grid_host)
            self._grid_layout.addWidget(btn, row, col)
            self._cells.append(btn)

        # 显示容器:Fixed 垂直策略让它恒等于网格 sizeHint 高度,
        # 子按钮严格落在容器内,绝不溢出遮挡下方 lbl_current。
        # 不再手动 setFixedHeight —— 那是之前遮挡 bug 的根源。
        #
        # 关键顺序:先 setVisible(True) 再 activate() ——
        # 对隐藏控件 activate() 可能跳过几何计算,导致 sizeHint 取到 0/陈旧值,
        # 父布局据此把 lbl_current 摆到格子上方造成遮挡(籽粒面板更矮,
        # 启动时需增高更多,这个竞态更明显)。
        self._grid_host.setVisible(True)
        self._grid_layout.activate()
        self._grid_host.updateGeometry()
        # 同步强制所有祖先布局重排(SpikePanel → 拍摄任务 → 滚动区),
        # 否则只 activate 自身布局时,外层几何仍是"未含网格"的旧值,
        # 内层在被压小的旧高度里排版 → lbl_current 落到格子上。
        self._relayout_ancestors()

    def _relayout_ancestors(self) -> None:
        """从本面板向上,逐级同步重排各祖先布局,确保新网格高度即时传播。"""
        w: Optional[QWidget] = self
        for _ in range(6):
            if w is None:
                break
            lay = w.layout()
            if lay is not None:
                lay.invalidate()
                lay.activate()
            w.updateGeometry()
            w = w.parentWidget()

    def set_automatic(self, enabled, *, custom=False):
        if self.automatic != enabled or self.custom != custom:
            self.automatic = enabled
            self.custom = custom
            self.btn_start.setVisible(not enabled)
            self._refresh()

    def select_retakes(self, positions):
        self.workflow.select_retakes(positions)
        self._completion_announced = False
        self._reset_timer.stop()
        self._show_collision("仅覆盖已确认的重拍位置。", ok=True)
        self._refresh()

    def release(self):
        """调用方负责核对没有仍在保存的任务。"""
        self._reset_timer.stop()
        self.workflow.reset()
        self._completion_announced = False
        self._clear_grid()
        self._show_collision("", ok=True)
        self._refresh()

    def _refresh(self) -> None:
        active = self.workflow.active

        if active and not self.automatic and self._disk_checker is not None:
            self.workflow.reevaluate_disk(self._disk_checker)

        configurable = not active and not self._start_busy
        self.sp_total.setEnabled(False)
        self.sp_start_rep.setEnabled(False)
        if self.cb_start_side is not None:
            self.cb_start_side.setEnabled(False)
        self.btn_start.setEnabled(configurable and not self.automatic)
        self.btn_reset.setEnabled((active or self.automatic) and not self._capture_busy)

        self._refresh_positions()

        total = len(self.positions())
        saved = self.workflow.saved_count
        self.count.setText(f"已保存  {saved} / {total}")
        if bool(saved) != self._has_saved:
            self._has_saved = bool(saved)
            themed(self.count, f"color: {SUCCESS};" if saved else "")
        if not active:
            unit = "每份" if self.custom else "每行"
            self.lbl_current.setText(f"{unit} {self.reps} 次，每次拍 1 张。" if self._single_side
                                     else f"{unit} {self.reps} 穗，每穗先拍正面，再拍侧面。")
        elif self.workflow.single_retake:
            self.lbl_current.setText("")
        elif self.workflow.retaking:
            self.lbl_current.setText("仅替换已勾选的位置，不增加完成数。")
        else:
            self.lbl_current.setText("")
        self.lbl_current.setVisible(bool(self.lbl_current.text()))

    def set_shutter_ready(self, ready: bool) -> None:
        if self._shutter_ready != ready:
            self._shutter_ready = ready
            self._refresh_positions()

    def _refresh_positions(self):
        # 暂停、换料核对或磁盘错误时不能指示操作员拍摄下一个位置。
        if not self.workflow.active or not self._cells:
            return
        for cell, step in zip(self._cells, self.workflow.steps()):
            if step.status == StepStatus.CURRENT and not self._shutter_ready:
                cell.apply_status(StepStatus.PENDING, self._step_desc(step.rep, step.side) + "  等待就绪")
            else:
                cell.apply_status(step.status, self._tooltip_for(step))

    def _tooltip_for(self, step) -> str:
        head = self._step_desc(step.rep, step.side)
        if step.status == StepStatus.PENDING:
            return f"{head}\n未拍"
        if step.status == StepStatus.CURRENT:
            return f"{head}\n当前要拍"
        if step.status == StepStatus.PASSED:
            sc = f"BRISQUE={step.score:.2f}" if step.score is not None else "已拍"
            return f"{head}\n合格 ({sc})"
        if step.status == StepStatus.SKIPPED:
            return f"{head}\n已存在(未本次拍)"
        if step.status == StepStatus.FAILED:
            sc = f"BRISQUE={step.score:.2f}" if step.score is not None else ""
            return f"{head}\n不合格 {sc} — 需重拍"
        if step.status == StepStatus.SAVING:
            return f"{head}\n质量通过，等待保存完成"
        if step.status == StepStatus.SAVE_FAILED:
            return f"{head}\n保存失败，请在照片列表中重试"
        return head
