"""二维码模式的预查、首拍锁定、换料和重拍。仅 UI 线程改变工作流。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from PyQt6.QtCore import QObject, QEvent, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QAbstractSpinBox, QLineEdit

from core.capture_storage import prepare_row_storage, StorageError, verify_custom_storage
from core.custom_material import CustomMaterial, material_text
from core.retake_storage import Original
from .capture_status import RetakeDialog, identity, pending_positions
from .controls import InfoButton
from .classic import layout as classic_view
from .classic.capture_status import RetakeDialog as ClassicRetakeDialog
from .preview_qr import PreviewScanner
from .photo_actions import retake_problem


class AutoCapture(QObject):
    _inspected = pyqtSignal(int, object, object, str)
    # 首轮的快速补查仍在 10 秒内结束。后续只在新预览帧核对同一挂牌后重试。
    RETRY_DELAYS = (2, 5, 10)

    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.scanner = PreviewScanner(self)
        self.scanner.observed.connect(self._observed)
        self._disk = ThreadPoolExecutor(1, thread_name_prefix="qr-storage")
        self._inspected.connect(self._on_inspected)
        self._inspection = None
        self._ticket = 0
        self._operation = ""
        self._cancel_single = False
        self._pressed = None
        self._dialog = None
        self.last_manual = None
        self.reopening = None
        self._before_single_locked = False
        self._cancel = threading.Event()
        self.originals = {}
        self.info = None
        self.expected = None
        self.declined = None
        self.error = self.scan_error = ""
        self._rejected = None
        self._retry_at = None
        self._retry_count = 0
        self._last_frame = self._last_read = 0.0
        self._saw_tag = False
        self.bind_view()
        QApplication.instance().installEventFilter(self)

    def bind_view(self):
        self._pressed = None
        self.panel = self.tab.spike_panel
        self.wf = self.panel.workflow
        self.bar = self.tab.banner
        self.bar.action.pressed.connect(self._press)
        self.bar.action.clicked.connect(self._act)
        self.bar.cancel.clicked.connect(self._keep)

    @property
    def enabled(self):
        return self.tab._prefix_source == "qr"

    def eventFilter(self, target, event):
        # 物理按键当场处理，不缓存意图。包括弹窗出现前已按下的长空格。
        if (event.type() not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                or event.key() != Qt.Key.Key_Space or not self.tab.isVisible()):
            return False
        app = QApplication
        if (isinstance(target, InfoButton) or target is self.panel.edit_reps
                or target is self.bar.cancel) and target.hasFocus():
            return False
        if app.activeModalWidget() is not None:
            # isAncestorOf 不跨越独立对话框窗口，顺着 parentWidget 查所属主窗口。
            owner = app.activeModalWidget()
            while owner is not None and owner is not self.tab.window():
                owner = owner.parentWidget()
            if owner is None:
                return False
        elif (app.activeWindow() is not self.tab.window() or app.activePopupWidget() is not None
              or event.modifiers() != Qt.KeyboardModifier.NoModifier):
            return False
        elif isinstance(app.focusWidget(), (QLineEdit, QAbstractSpinBox, InfoButton)):
            return False
        elif event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
            if self.tab.btn_snap.isEnabled() and self.allowed():
                self.tab.snap()
        event.accept()
        return True

    def offer(self, frame, stamp):
        if (not self.enabled or self.tab._closing or self.tab._shutting_down
                or QApplication.activeModalWidget() not in (None, self._dialog)
                or not self.tab.isVisible() or self.tab.window().isMinimized() or not self.tab._stream):
            return
        if self._last_frame and stamp - self._last_frame > self.scanner.max_age:
            # 即使 UI 的轮询定时器尚未执行，也不能让断流前的证据跨越空档。
            self.invalidate(reason="预览中断，正在重新核对")
        self._last_frame = stamp
        if not self.tab._snap_in_flight:
            self.scanner.offer(frame, stamp)

    def _drop_inspection(self):
        self._ticket += 1
        if self._inspection is not None:
            self._inspection.cancel()
            self._inspection = None

    def invalidate(self, *, release=False, reason="", keep_row=False):
        """不影响已进入保存队列的成果。锁定中的 A 必须重新识别和查询后才能继续。"""
        self._cancel.set()
        self._cancel = threading.Event()
        self.scanner.reset()
        self._drop_inspection()
        self.tab._invalidate_qr_request()
        if self.enabled:
            self.tab.btn_snap.setEnabled(False)
        self.tab.view.clear_qr_outline()
        self._last_frame = self._last_read = 0.0
        self._saw_tag = False
        self.info = self.expected = self.declined = self._rejected = None
        self._reset_retry()
        self.error, self.scan_error = "", reason
        if self._dialog:
            self._dialog.reject()
        if release or (self.enabled and not keep_row and not self.panel.locked and not self.tab._pending()):
            self.release()
        self.render()

    def release(self):
        self._drop_inspection()
        self.panel.locked = False
        self.originals.clear()
        self.declined = None
        self.panel.release()
        tab = self.tab
        tab._clear_tag_identity()
        tab.le_prefix.clear()
        if tab._save_root:
            tab._save_dir = tab._save_root
            tab.lbl_save_dir.setText(str(tab._save_dir))
            tab.lbl_save_dir.setToolTip(str(tab._save_dir))
        tab._update_prefix_source_controls()

    def _observed(self, result, problem):
        tab = self.tab
        if not self.enabled or not tab.isVisible() or tab._shutting_down or not tab._stream:
            return
        code = result.code if result else None
        if self.retrying and code != (self._rejected or tab._qr_request_code):
            self._reset_retry()
        if tab._qr_request_pending and code != tab._qr_request_code:
            tab._invalidate_qr_request()
        self.scan_error = problem
        if result:
            self._last_read = time.perf_counter()
            self._saw_tag = True
            tab.view.show_qr_outline(result.points, 750)
        else:
            if time.perf_counter() - self._last_read > 2.5:
                self.info = None
            tab.view.clear_qr_outline()
        if not self.scanner.stable:
            self._drop_inspection()
            if not self.panel.locked and not tab._pending() and self.wf.active and code != tab._active_field_tag_code:
                self.release()
            if self._dialog:
                self._dialog.reject()
        else:
            self._reconcile(new_frame=True)
        tab._refresh_capture_capacity()

    def _reconcile(self, *, new_frame=False):
        """唯一稳定码才预查。暂时性网络错误经过退避后才能再次查询。"""
        tab = self.tab
        code = self.scanner.stable
        if not code or tab._shutting_down or not tab.isVisible() or not self.enabled:
            return
        if self.expected and code != self.expected:
            return
        if tab._qr_request_pending or self._inspection is not None:
            return
        if self._rejected == code:
            if not new_frame or self._retry_at is None or time.perf_counter() < self._retry_at:
                return
            self._retry_at = None
        elif self._rejected:
            self._reset_retry()
        if self._rejected:
            self.error, self._rejected = "", None
        if self.wf.active and not self.panel.locked and tab._active_field_tag_code != code:
            if tab._pending():
                return
            self.release()
        if not self.info or self.info.code != code:
            self.info = None
            reason = tab._source_problem()
            if reason:
                self.reject(code, reason)
                return
            tab._qr_request_id += 1
            tab._qr_request_code = code
            tab._set_qr_request_pending(True)
            tab._lookup_field_tag(tab._qr_request_id, code)
            return
        if self.wf.active:
            if tab._active_field_tag_code == code:
                if tab._qr_info != self.info:
                    self.reject(code, "本行信息已变更，请核对材料后重置")
                else:
                    self.declined = None
            # B 只显示身份，不能改变锁定中的 A 的目录、元数据和位置。
            return
        root = tab._save_root or tab._save_dir
        if root is None:
            return
        self._ticket += 1
        ticket, info = self._ticket, self.info
        mode, extension = tab.mode, tab.cb_format.currentText()
        positions = self.panel.positions()

        def inspect():
            storage, existing, problem = None, set(), ""
            try:
                storage = prepare_row_storage(root, info=info, mode=mode,
                                              extension=extension, reserve=False)
                existing = storage.existing(positions)
            except (OSError, ValueError) as exc:
                problem = str(exc)
            except Exception:
                problem = "无法核对本行目录，请检查磁盘和目录归属"
            if not self.scanner.closed:
                try:
                    self._inspected.emit(ticket, storage, existing, problem)
                except RuntimeError:
                    pass

        self._inspection = self._disk.submit(inspect)

    def _on_inspected(self, ticket, storage, existing, problem):
        if self._ticket != ticket:
            return
        self._inspection = None
        if not self.info or self.scanner.stable != self.info.code or self.wf.active:
            return
        if problem:
            self.reject(self.info.code, problem)
        else:
            self.expected = None
            self.tab._show_identity(self.info)
            self.tab._use_storage(storage)
            self.panel.start_with_prefix(storage.prefix, checked=True, existing=existing)
            self.tab._refresh_capture_capacity()

    def resolved(self, info):
        if self.scanner.stable != info.code or not self.tab.isVisible():
            return
        self._reset_retry()
        self.info = info
        self._reconcile()
        self.render()

    @property
    def retrying(self):
        return self._retry_count > 0

    def _reset_retry(self):
        if self._retry_at is not None:
            self.error, self._rejected = "", None
        self._retry_at = None
        self._retry_count = 0

    def reject(self, code, problem, *, retryable=False):
        if (retryable and self.enabled and not self.tab._offline and code
                and self.scanner.stable == code and self._retry_count < len(self.RETRY_DELAYS)):
            delay = self.RETRY_DELAYS[self._retry_count]
            self._retry_count += 1
            self._retry_at = time.perf_counter() + delay
            problem = (f"{problem} 保持挂牌入镜，{delay} 秒后自动重试"
                       f"（{self._retry_count}/{len(self.RETRY_DELAYS)}）。")
        else:
            if retryable and self._retry_count >= len(self.RETRY_DELAYS):
                problem += " 自动重试已结束，请检查网络后点「重新核验」。"
            self._reset_retry()
        self._rejected, self.error = code, problem
        self.info = None
        self.render()

    def matched(self):
        return bool(self.tab.isVisible() and self.tab._stream and self.scanner.stable
                    and not self.tab._qr_request_pending and not self.error and not self.expected
                    and self.info and self.info.code == self.scanner.stable
                    and self.tab._qr_info == self.info and self.wf.active)

    def allowed(self):
        return (not self.enabled or (self.tab._brisque_ok and self.matched())) and self._dialog is None

    def tick(self):
        if self.enabled and self._last_frame:
            if time.perf_counter() - self._last_frame > self.scanner.max_age:
                self.invalidate(reason="预览已过期，请检查取流并保持挂牌清晰")
            elif self.scanner.stale and not self.scanner.busy and not self.tab._snap_in_flight:
                # 快门核验期间主动暂停预览解码。取流仍新鲜时只撤销识别置信度，
                # 同一来源、同一挂牌的已完成查询可在重新连续识别后复用。
                self.scanner.reset()
                self._reset_retry()
                self._drop_inspection()
                if self.tab._qr_request_pending:
                    self.tab._invalidate_qr_request()
                self.tab.view.clear_qr_outline()
                if self._dialog:
                    self._dialog.reject()
        self.render()

    def submitted(self):
        if self.enabled:
            self.panel.locked = True
            self.tab._update_prefix_source_controls()

    def finished(self, event):
        if event.session != self.wf.session_id:
            return
        if event.state == "capture_failed" and self.enabled:
            # 失效后的识别必须来自新的预览帧；绝不重放按键。
            self.scanner.reset()
            self.scan_error = event.message
            self.tab.view.clear_qr_outline()
            if self.wf.saved_count == 0 and not self.tab._pending() and not self.wf.retaking:
                self.panel.locked = False
                self.tab._update_prefix_source_controls()
        if event.state == "saved":
            replaced = self.originals.pop((event.metadata.rep, event.metadata.side or ""), None)
            if replaced and not self.wf.retaking:
                self.panel._show_collision("", ok=True)
            if self.wf.is_complete() and not self.tab._pending():
                self.panel.locked = False
                self.tab._update_prefix_source_controls()
                if self.enabled:
                    self._reconcile()

    def shutter_options(self, step):
        """只快照不可变参数。工作线程不读取 Qt 控件或随后的预览。"""
        original = self.originals.get((step.rep, step.side))
        if step.selected_retake != (original is not None):
            raise ValueError("重拍选择已经改变，请重新选择")
        options = dict(original=original, require_quality=True)
        if self.tab.custom_mode:
            # 仅按按下快门时已核对的归属写入，序号和格式不从输入框推断。
            tab = self.tab
            root, mode, info = tab._save_root, tab.mode, tab.capture_info
            expected, device = tab._row_storage, tab._device

            def confirm_custom():
                device.check()
                verify_custom_storage(root, info, mode, expected)

            return dict(options, confirm_storage=confirm_custom)
        if not self.enabled:
            return options
        if not self.matched():
            raise ValueError("挂牌已变化，请等待重新识别")
        tab = self.tab
        info, expected = self.info, tab._row_storage
        root, mode = tab._save_root, tab.mode
        db = tab._tag_db if tab._offline else None
        device = tab._device

        def confirm():
            if device:
                device.check()
            if db:
                db.check_current()
            actual = prepare_row_storage(root, info=info, mode=mode, extension=expected.extension)
            if (actual.folder, actual.prefix, actual.extension) != (
                    expected.folder, expected.prefix, expected.extension):
                raise StorageError("保存位置已变化，请重置后重新核对")

        return dict(options, expected_tag=info.code, cancelled=self._cancel, confirm_storage=confirm)

    def _conflict(self):
        return bool(self.enabled and self.panel.locked and self.info and self.tab._qr_info
                    and self.info.code == self.scanner.stable and not self.error
                    and self.info.code != self.tab._active_field_tag_code)

    def _press(self):
        self._pressed = self._operation, self.wf.session_id, self.scanner.stable

    def _act(self):
        tab = self.tab
        if self._pressed != (self._operation, self.wf.session_id, self.scanner.stable):
            return
        if self._operation == "folder":
            tab.choose_save_dir()
        elif self._operation == "retry":
            self.invalidate()
        elif self._operation == "retake":
            self._retake()
        elif self._operation in ("switch", "review") and self._conflict() and not tab._pending():
            if self._operation == "review":
                self.declined = None
                self.render()
                return
            # 已收到所有终态，释放 A 后仍需重新连续识别 B。保留同一次有效预查。
            self.expected = self.info.code
            self.release()
            self.scanner.reset()
            self.tab.view.clear_qr_outline()
            self.tab._refresh_capture_capacity()
        tab.view.setFocus()

    def _keep(self):
        if self.wf.single_retake and self._cancel_single:
            if not self.tab._pending() and not self.tab._snap_in_flight:
                self.wf.cancel_single_retake()
                self.originals.clear()
                self.panel.locked = self._before_single_locked
                self.panel._completion_announced = self.wf.is_complete()
                self.tab.gallery.mark_complete(self.wf.is_complete())
                self.panel._show_collision("", ok=True)
                self.panel.request_refresh()
                self.tab._update_prefix_source_controls()
                self.tab._refresh_capture_capacity()
                self.tab.gallery.locate_current()
                self.tab.view.setFocus()
            return
        if self._conflict():
            self.declined = self.info.code
            self.render()
        self.tab.view.setFocus()

    def retake_problem(self, key, path):
        t = self.tab
        if self.wf.retaking:
            return "请先完成当前重拍，或回到拍摄页取消单张重拍"
        if self.wf.active:
            if self.enabled and not self.matched():
                return "请将本行挂牌放回取景区，等待识别"
            return retake_problem(t, key, path, t.capture_info, t._row_storage)
        if self.enabled or not self.last_manual:
            return "请先核对照片所属的材料"
        info, storage = self.last_manual
        if isinstance(info, CustomMaterial):
            if (not t.custom_mode or material_text(t.le_population.text()) != info.population_name
                    or material_text(t.le_prefix.text()) not in ("", info.accession_no)):
                return "请先核对照片所属的群体和材料"
        elif t.custom_mode or t.le_prefix.text().strip() not in ("", info.code):
            return "请先核对正在输入的挂牌"
        return retake_problem(t, key, path, info, storage)

    def reopen_manual(self, key, original):
        info, _ = self.last_manual
        if isinstance(info, CustomMaterial):
            self.tab.le_prefix.setText(info.accession_no)
            self.tab._start_custom_material(reopening=(info, key, original))
            return
        self.reopening = (self.tab._qr_request_id + 1, info, key, original)
        self.tab.le_prefix.setText(info.code)
        self.tab._on_workflow_start_requested()

    def select_single(self, key, original):
        t = self.tab
        if (not self.wf.active or t._pending() or t._snap_in_flight or t.pipeline.has_failures
                or t._closing or t._shutting_down):
            raise ValueError("请先确认本行并等待保存完成")
        reason = self.retake_problem(key, original.path)
        if reason:
            raise ValueError(reason)
        if original != Original.inspect(original.path):
            raise ValueError("照片已变化，请重新打开预览")
        self.wf.select_single_retake(*key)
        self.originals = {key: original}
        self._before_single_locked = self.panel.locked
        self.panel._reset_timer.stop()
        self.panel._completion_announced = False
        self.panel.locked = True
        self.panel._show_collision("", ok=True)
        self.panel.request_refresh()
        t.gallery.mark_complete(False)
        t._update_prefix_source_controls()
        t._refresh_capture_capacity()
        t.gallery.locate_current()

    def present_single(self):
        if not self.wf.single_retake or self.tab._pending() or self.tab._snap_in_flight:
            return False
        step = self.wf.current_step()
        if step is None:
            return False
        detail = self.tab._position_prompt(self.wf)
        title = "新照片保存成功后替换原图"
        if self.tab.classic:
            title, detail = detail, title
        self._show("locked", title, detail, "single", position_text=True)
        return True

    def unfinished(self):
        """区分原来缺的照片和已保存、正等着重拍的照片。"""
        wf = self.wf
        missing = wf.missing()
        selected = [s for s in wf.steps() if s.selected_retake]
        parts = []
        for action, steps in (("待重拍", selected), ("缺少", missing)):
            if not steps:
                continue
            detail = pending_positions(steps)
            if self.tab.classic:
                if wf.total <= 5:
                    detail = "、".join(s.label for s in steps)
                elif len(detail) > 45:
                    detail = f"{len(steps)} 张"
            parts.append(f"{action} {detail}")
        return "，".join(parts)

    def _retake(self):
        tab = self.tab
        if not self.wf.is_complete() or tab._pending() or not self.allowed():
            return
        session = self.wf.session_id
        self.panel._reset_timer.stop()
        dialog_type = ClassicRetakeDialog if tab.classic else RetakeDialog
        dialog = self._dialog = dialog_type(tab, tab.capture_info, self.wf.steps())
        try:
            if not dialog.exec() or not dialog.positions():
                return
            if (session != self.wf.session_id or not self.wf.is_complete() or tab._pending()
                    or (self.enabled and not self.matched())):
                return
            selected = dialog.positions()
            originals = {}
            for key in selected:
                originals[key] = Original.inspect(tab._row_storage.photo_path(*key))
            self.panel.select_retakes(selected)
            tab.gallery.mark_complete(False)
            self.originals = originals
            self.panel.locked = True
            tab._update_prefix_source_controls()
        except (ValueError, OSError) as exc:
            tab.view.show_warning(str(exc), 6000)
        finally:
            self._dialog = None
            dialog.deleteLater()
            tab._refresh_capture_capacity()

    def _show(self, kind, title, detail, operation="", action="", cancel="", *, position_text=False):
        self._cancel_single = (self.wf.single_retake and not cancel and not self.tab._pending()
                               and not self.tab._snap_in_flight and not self.tab.pipeline.has_failures)
        if self._cancel_single:
            cancel = "取消重拍"
        self._operation = operation
        if self.tab.classic:
            if self.enabled and self.tab.isVisible() and self.bar.kind != kind:
                message = {"error": "已暂停抓拍，请按上方提示处理", "complete": "本行已保存"}.get(kind, "")
                self.tab._status(message, side=True)
            self.bar.present(kind, title, detail, action, cancel)
            return
        if self.enabled and self.tab.isVisible() and self.bar.kind != kind:
            self.tab._status("", side=True)
        self.bar.present(kind, title, detail, action, cancel, position_text=position_text)

    def render(self):
        if self.tab.classic:
            return classic_view.render(self)
        tab, wf = self.tab, self.wf
        if tab._shutting_down:
            return
        if not self.enabled and not (wf.is_complete() or wf.retaking):
            self.bar.hide()
            return
        if tab.pipeline.has_failures:
            self._show("error", "保存失败，已暂停抓拍", tab._save_failure_detail())
            return
        if self.enabled:
            if not tab._brisque_ok:
                self._show("error", "质量评分不可用", "请检查评分模型，完整解压软件后重新打开。")
                return
            if tab._snap_in_flight:
                self._show("locked", "正在核对画面", "请保持位置，等待核对挂牌和质量。")
                return
            if self.error:
                title = "等待自动重试" if self.retrying else "请核对挂牌与设置"
                self._show("error", title, self.error, "retry", "重新核验")
                return
            if not self._last_frame:
                if self.scan_error:
                    self._show("error", "暂停抓拍", self.scan_error)
                else:
                    self._show("waiting", "等待识别", "开启连续采集，只放一张挂牌。就绪后按空格抓拍。")
                return
            if self.scan_error:
                if not self._saw_tag and not self.panel.locked and "未找到" in self.scan_error:
                    self._show("waiting", "等待识别", "将一张清晰、完整的挂牌置于画面内。")
                else:
                    locked = f"已锁定 {identity(tab._qr_info)}。 " if self.panel.locked and tab._qr_info else ""
                    self._show("error", "暂停抓拍，请核对画面", locked + self.scan_error)
                return
            code = self.scanner.stable
            if self.expected and code and code != self.expected:
                self._show("error", "切换后挂牌不符", f"请放回 {self.expected}，当前检测到 {code}。", "retry", "重新识别")
                return
            if not code or not self.info or self.info.code != code or tab._qr_request_pending:
                self._show("reading", "正在识别" + (f" {code}" if code else ""),
                           "正在核验田间行，请稍候。" if code else "保持挂牌稳定，等就绪后再按空格。")
                return
            if self._conflict():
                a, b = tab._qr_info, self.info
                if tab._pending():
                    self._show("locked", "正在保存上一份", f"{identity(a)} 保存后再核对 {identity(b)}。")
                elif self.declined == b.code:
                    self._show("error", f"已保留 {identity(a)}", f"当前为 {identity(b)}。请放回原挂牌，或重新确认切换。",
                               "review", "重新确认切换")
                else:
                    question = f"是否提前结束 {a.accession_no} 并切换到 {b.accession_no}？"
                    if len(question) > 17:
                        question = "是否提前切换材料？"
                    self._show("error", question,
                               f"当前  {identity(a)}\n换为  {identity(b)}\n"
                               f"已保存 {wf.saved_count}/{len(wf.steps())}，{self.unfinished()}\n"
                               "已保存的照片会保留，可稍后续拍。",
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
        row = "自定义材料" if tab.custom_mode else f"第 {tab._qr_info.row_no} 行"
        progress = f"已保存 {wf.saved_count}/{len(wf.steps())}"
        if wf.is_complete() and not tab._pending():
            if self.enabled:
                hint = "请换下一份材料。"
            elif tab.custom_mode and self.panel.auto_reset_pending:
                hint = "即将清空材料名称，群体名称保留。"
            elif self.panel.auto_reset_pending:
                hint = "1.5 秒后自动重置。重置后可重新输入原挂牌号重拍。"
            else:
                hint = "换料请点「重置」，也可选择位置重拍。"
            title = "本份完成" if tab.custom_mode else "本行完成"
            self._show("complete", f"{title}  {wf.saved_count}/{len(wf.steps())}", hint,
                       "retake", "选择重拍位置")
        elif wf.current_step() is None or not tab.pipeline.can_accept(tab._estimated_capture_bytes()):
            self._show("locked", "正在保存", f"{progress}，请稍候。")
        else:
            detail = tab._position_prompt(wf)
            if self.panel.locked:
                self._show("locked", f"已锁定{row}", detail, position_text=True)
            else:
                self._show("ready", f"{row}已就绪", detail, position_text=True)

    def shutdown(self):
        QApplication.instance().removeEventFilter(self)
        self._cancel.set()
        self.scanner.shutdown()
        self._drop_inspection()
        self._disk.shutdown(wait=False, cancel_futures=True)
