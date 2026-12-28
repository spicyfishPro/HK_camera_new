from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from capture_fixtures import tag_payload, write_tag_database
from device_fixtures import LabDevice
from test_acquisition_metadata import sample_frame, xmp_json
from test_capture_ui import pump
from test_qr_ui import QT_AVAILABLE, QApplication, _FakeScorer
from core.acquisition_metadata import FrameSnapshot
from core.progress_sync import SyncService, DEVICE_PREFIX


@unittest.skipUnless(QT_AVAILABLE, "需要 Qt")
class DeviceUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if not cls.app.styleSheet():
            cls.app.setStyle("Fusion")

    def setUp(self):
        from ui.main_window import MainWindow

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lab = LabDevice()
        self.service = SyncService(
            self.root / "queue", transport=Mock(), start=False, device=self.lab.client
        )
        self.db = write_tag_database(
            self.root / "field-tags-20261225.sqlite3",
            tag_payload(entry=1, row="012", number="RIL12"),
            tag_payload(entry=2, ck=True),
            dict(
                tag_payload(entry=3, number="外01", group="模拟批次", row="01-A02"),
                source_reference={"kind": "external"},
                section=None,
            ),
        )
        with (
            patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()),
            patch("ui.main_window.ROOT_USER", self.root),
        ):
            self.window = MainWindow(reporter=self.service)
        self.bar = self.window.tag_source
        self.reg = self.bar.registration
        self.wheat = self.window.wheat_tab
        self.grain = self.window.grain_tab
        for tab in (self.wheat, self.grain):
            tab._save_root = tab._save_dir = self.root / tab.mode
            tab._request_field_tag_api = Mock(
                side_effect=AssertionError("personal API not allowed")
            )
            tab.view.show_warning = Mock()
            tab._append_capture_log = Mock()
            tab._err = Mock()
        self.window.show()
        self.window._cancel_auto_connect()
        self.app.processEvents()

    def tearDown(self):
        from PyQt6.QtCore import QEvent
        self.window.close()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.tmp.cleanup()

    def test_registration_ambiguity_unknown_and_invalidation(self):
        self.bar.source.setCurrentIndex(1)
        self.assertFalse(self.service.offline)
        for tab in (self.wheat, self.grain):
            self.assertTrue(tab.le_bearer_key.isHidden())
            self.assertFalse(tab._check_tag_source())
        self.reg.name.setText("不存在")
        with patch("ui.device_access.QMessageBox.warning") as msg:
            self.reg.submit()
            msg.assert_called_once()
        self.assertIsNone(self.wheat._person)
        self.reg.name.setText("张三")
        with patch.object(self.reg, "_choose", return_value=None) as select:
            self.reg.submit()
            self.assertEqual(len(select.call_args.args[0]), 2)
        self.assertIsNone(self.wheat._person)
        with patch.object(self.reg, "_choose", side_effect=lambda hits: hits[1]):
            self.reg.submit()
        for tab in (self.wheat, self.grain):
            self.assertEqual(tab._person, {"id": 7, "display_name": "张三"})
        self.reg.name.setText("王小禾")
        self.assertIsNone(self.wheat._person)
        self.reg.submit()
        self.assertEqual(self.wheat._person["id"], 9)
        self.bar.load_file(self.root / "不存在.sqlite3")
        self.assertIsNone(self.wheat._person)
        self.assertFalse(self.lab.actions)

    def test_same_name_dialog_requires_explicit_selection(self):
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QComboBox, QDialogButtonBox

        observed = []

        def pick():
            dialog = self.app.activeModalWidget()
            if dialog is None:
                return
            try:
                box = dialog.findChild(QComboBox)
                ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
                observed.append((box.currentData(), ok.isEnabled(), box.count()))
                box.setCurrentIndex(2)
                observed.append((box.currentText(), ok.isEnabled()))
                ok.click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        self.bar.source.setCurrentIndex(1)
        self.reg.name.setText("张三")
        QTimer.singleShot(25, pick)
        self.reg.submit()
        self.assertEqual(observed, [(None, False, 3), ("张三  U7", True)])
        self.assertEqual(self.reg.person, {"id": 7, "display_name": "张三"})
        self.assertFalse(self.lab.actions)

    def test_local_shutter_xmp_lease_and_group_lock(self):
        self.bar.source.setCurrentIndex(1)
        self.reg.name.setText("王小禾")
        self.reg.submit()
        t = self.wheat
        t.le_prefix.setText("P2")
        t._on_workflow_start_requested()
        self.assertFalse(t.spike_panel.workflow.active)
        t.le_prefix.setText("P3")
        t._on_workflow_start_requested()
        self.assertFalse(t.spike_panel.workflow.active)
        t.le_prefix.setText("P1")
        t._on_workflow_start_requested()
        self.assertTrue(t.spike_panel.workflow.active, t.view.show_warning.call_args)
        self.assertFalse(self.reg.name.isEnabled())
        self.assertFalse(self.bar.source.isEnabled())
        t.camera.is_connected = lambda: True
        t.camera.device = None
        t._get_current_frame_snapshot_for_snap = lambda: FrameSnapshot(
            np.zeros((13, 20, 3), np.uint8),
            replace(sample_frame(), received_at=datetime.now().astimezone().isoformat()),
        )
        t.snap()
        t._err.assert_not_called()
        self.assertTrue(pump(lambda: self.window.pipeline.pending_count == 0))
        path = t._save_dir / "RIL12_行012_Rep1_front.png"
        _, types, blocks = cv2.imdecodeWithMetadata(np.fromfile(str(path), np.uint8))
        raw = bytes(blocks[list(types).index(cv2.IMAGE_METADATA_XMP)]).rstrip(b"\x00")
        xmp = xmp_json(raw)
        person = xmp["planting"]
        self.assertEqual(person["attribution"], "self_reported")
        self.assertEqual(person["authorized_device_id"], self.lab.client.device_id)
        self.assertEqual(person["photographer"], self.reg.person)
        self.assertNotIn(self.lab.application["data"]["public_key"].encode(), raw)
        ((capture_id, body, actor, _),) = self.service.outbox.pending()
        self.assertEqual(actor, DEVICE_PREFIX + self.lab.client.device_id)
        self.assertEqual(json.loads(body)["person_id"], 9)
        self.assertEqual(json.loads(body)["person_name"], "王小禾")
        self.assertEqual(capture_id, xmp["capture_id"])
        self.assertFalse(self.lab.actions)
        self.lab.now += 91 * 86400
        t.snap()
        self.assertIn("到期", t.view.show_warning.call_args.args[0])
        self.assertEqual(len(self.service.outbox.pending()), 1)

    def test_device_signup_dialog_and_layout(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QLabel
        from ui.device_access import DeviceDialog

        dlg = DeviceDialog(self.service, self.window)
        dlg.show()
        self.app.processEvents()
        self.assertIn("一号测试机", dlg.status.text())
        self.assertNotIn(self.lab.client.device_id, dlg.status.text())
        self.assertIn(self.lab.client.fingerprint, dlg.device_info.toolTip())
        dlg.device_info.click()
        self.app.processEvents()
        panel = dlg.device_info.panel
        self.assertTrue(panel.isVisible())
        for field in (self.lab.client.device_id, self.lab.client.fingerprint):
            shown = next(w for w in panel.findChildren(QLabel) if w.text() == field)
            self.assertTrue(shown.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse)
            self.assertTrue(shown.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByKeyboard)
        QTest.keyClick(panel, Qt.Key.Key_Escape)
        self.assertFalse(panel.isVisible())
        self.assertTrue(dlg.isVisible())
        self.assertFalse(self.service.outbox.legacy_waiting())
        dlg.close()
        self.bar.source.setCurrentIndex(1)
        self.reg.name.setText("王小禾")
        self.reg.submit()
        for width, height in ((1000, 600), (1366, 768)):
            self.window.resize(width, height)
            for _ in range(3):
                self.app.processEvents()
            self.assertFalse(self.window.tabs.tabBar().geometry().intersects(self.bar.geometry()))
            self.assertGreaterEqual(self.bar.width(), self.bar.minimumSizeHint().width())
            self.assertTrue(self.reg.manage.isVisible())
            output = os.getenv("CAPTURE_DEVICE_PREVIEW")
            if output:
                scale = os.getenv("QT_SCALE_FACTOR", "1")
                self.assertTrue(
                    self.window.grab().save(str(Path(output) / f"device-{width}-{scale}.png"))
                )

    def test_online_lookup_timer_stops_before_modal_folder_picker(self):
        t = self.wheat
        t._save_root = t._save_dir = None
        t.set_registration(tag_payload()["photographer"])
        self.lab.handler = lambda *_: (200, tag_payload())
        t.le_prefix.setText("P1")
        state = []

        def choose(*args):
            state.append((t._qr_timeout_timer.isActive(), t._qr_request_pending, t.tag_locked()))
            t._on_field_tag_request_timeout()
            t._on_workflow_start_requested()
            return str(self.root / "photos")

        with patch("ui.capture_widget.QFileDialog.getExistingDirectory", side_effect=choose):
            t._on_workflow_start_requested()
            self.assertTrue(pump(lambda: t.spike_panel.workflow.active))
        self.assertEqual(state, [(False, True, True)])
        self.assertEqual(self.lab.actions, ["tag"])
        t.view.show_warning.assert_not_called()

    def test_online_exact_name_and_external_grain(self):
        def handler(action, data):
            if action == "people":
                self.assertEqual(data, {"name": "王小禾"})
                return 200, {"matches": [{"id": 9, "display_name": "王小禾"}]}
            self.assertEqual(action, "tag")
            self.assertEqual(data, {"person_id": 9, "person_name": "王小禾", "code": "P3"})
            return 200, dict(
                tag_payload(entry=3, number="外01", row="A1"),
                photographer={"id": 9, "display_name": "王小禾"},
                source_reference={"kind": "external"},
                section=None,
            )

        self.lab.handler = handler
        self.reg.name.setText("王小禾")
        self.reg.submit()
        self.assertTrue(pump(lambda: self.grain._person is not None))
        self.window.tabs.setCurrentIndex(1)
        self.grain.le_prefix.setText("P3")
        self.grain._on_workflow_start_requested()
        self.assertTrue(pump(lambda: not self.grain._qr_request_pending))
        self.assertEqual(self.grain.spike_panel.workflow.prefix, "外01_行A1")
        self.assertEqual(self.lab.actions, ["people", "tag"])
        self.assertEqual(self.grain._report_context["person_id"], 9)
        self.assertFalse(self.service.keys)
        self.service._transport.assert_not_called()

    def _start_from_keyboard(self, tab):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        self.bar.source.setCurrentIndex(1)
        self.reg.name.setText("王小禾")
        self.reg.submit()
        self.window.activateWindow()
        tab.le_prefix.setFocus()
        self.app.processEvents()
        self.assertTrue(tab.btn_prefix_manual.isChecked())
        QTest.keyClicks(tab.le_prefix, "P1")
        QTest.keyClick(tab.le_prefix, Qt.Key.Key_Return)
        self.assertTrue(pump(lambda: tab.spike_panel.workflow.active))
        self.assertEqual(tab.spike_panel.workflow.saved_count, 0)
        self.assertFalse(tab.le_prefix.isVisible())
        self.assertFalse(tab.spike_panel.btn_start.isVisible())
        self.assertIn("RIL12", tab.lbl_planting_info.text())

    def test_manual_enter_then_space_saves_exactly_one(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from qr_frames import SimulatedStream, card

        t = self.wheat
        stream = SimulatedStream(t, card("P1"))
        t.camera.set_float = Mock()
        t.camera.get_float = Mock(return_value=None)
        try:
            self._start_from_keyboard(t)
            self.assertEqual(stream.shutters, [])
            self.assertTrue(pump(lambda: t.btn_snap.isEnabled() and t.manual_hint.isVisible()))
            self.assertIn("Rep1 正面", t.manual_hint.detail.text())
            t.settings_button.click()
            t.sp_exposure.setFocus()
            self.app.processEvents()
            QTest.keyClick(t.sp_exposure, Qt.Key.Key_Space)
            self.assertEqual(stream.shutters, [])
            t.settings_button.click()
            self.app.processEvents()
            self.assertTrue(t.view.hasFocus())
            QTest.keyClick(t.view, Qt.Key.Key_Space)
            self.assertTrue(pump(lambda: t.spike_panel.workflow.saved_count == 1 and not t._pending()))
            self.assertEqual(len(stream.shutters), 1)
            self.assertIn("Rep1 侧面", t.manual_hint.detail.text())
            self.assertTrue(t.space_key.isVisible())
            self.assertNotIn("待保存 1", self.window._right_status.text())
            self.assertTrue((t._save_dir / "RIL12_行012_Rep1_front.png").exists())
            self.assertFalse(self.lab.actions)
        finally:
            t._stream = None

    def test_gallery_pairs_fit_and_shutter_stays_in_view(self):
        from PyQt6.QtCore import QPoint, QRect
        from PyQt6.QtTest import QTest

        t = self.wheat
        self._start_from_keyboard(t)
        grid = t.gallery.list
        self.assertEqual(t.gallery.model.rowCount(), 10)
        for width, height in ((1600, 900), (1000, 600), (1366, 768), (1920, 1080), (1211, 700)):
            with self.subTest(size=(width, height)):
                self.window.resize(width, height)
                # 连续检查重排中的位置，不能只在最后一帧检查。提示换行时快门也应贴底。
                for _ in range(4):
                    self.app.processEvents()
                    bottom = t.btn_snap.mapTo(t, QPoint()).y() + t.btn_snap.height()
                    self.assertEqual(t.height() - bottom, 18)
                QTest.qWait(45)
                rects = [grid.visualRect(grid.model().index(i)) for i in range(10)]
                for front, side in zip(rects[::2], rects[1::2]):
                    self.assertEqual(front.y(), side.y())
                    self.assertLess(front.right(), side.left())
                    self.assertTrue(grid.viewport().rect().contains(front))
                    self.assertTrue(grid.viewport().rect().contains(side))
                self.assertEqual(grid.horizontalScrollBar().maximum(), 0)
                self.assertFalse(self.window.tabs.tabBar().geometry().intersects(self.bar.geometry()))
                anchor = t.btn_snap.mapTo(t, QPoint())
                self.assertTrue(t.rect().contains(QRect(anchor, t.btn_snap.size())))
                self.assertGreaterEqual(t.btn_snap.height(), 48)
                t.settings_button.click()
                for i in range(3):
                    t.param_tabs.setCurrentIndex(i)
                    QTest.qWait(15)
                    area = t.param_tabs.currentWidget()
                    # macOS 首次展开滚动条时，内容宽度在下一轮布局才跟随视口。
                    # 保留重排过程中的快门检查，设置页仅在布局完成后量宽。
                    self.assertTrue(
                        pump(lambda: area.isVisible() and
                             area.widget().width() <= area.viewport().width(), timeout=1),
                        f"tab={i}, visible={area.isVisible()}, "
                        f"content={area.widget().width()}, viewport={area.viewport().width()}",
                    )
                    self.assertLessEqual(area.widget().width(), area.viewport().width())
                    self.assertEqual(anchor, t.btn_snap.mapTo(t, QPoint()))
                t.settings_button.click()
                t.task_scroll.verticalScrollBar().setValue(t.task_scroll.verticalScrollBar().maximum())
                self.app.processEvents()
                self.assertEqual(anchor, t.btn_snap.mapTo(t, QPoint()))
                self.assertTrue(t.manual_hint.isVisible())

    def test_grain_has_one_column_and_no_wheat_sides(self):
        from PyQt6.QtTest import QTest

        self.window.resize(1000, 600)
        self.window.tabs.setCurrentIndex(1)
        t = self.grain
        self._start_from_keyboard(t)
        QTest.qWait(80)
        gallery = t.gallery
        self.assertEqual(gallery.mode, 'grain')
        self.assertEqual(gallery.model.rowCount(), 3)
        rects = [gallery.list.visualRect(gallery.model.index(i)) for i in range(3)]
        self.assertEqual(len({r.left() for r in rects}), 1)
        self.assertEqual(len({r.top() for r in rects}), 3)
        for r in rects:
            self.assertTrue(gallery.list.viewport().rect().contains(r))
        self.assertFalse(any(e.side for e in gallery.model.entries))

    def test_zoom_respects_manual_inspection_and_refits_on_resize(self):
        from PyQt6.QtTest import QTest

        t = self.wheat
        v = t.view
        self.window.resize(1000, 600)
        v.set_bgr(np.zeros((980, 1500, 3), np.uint8))
        QTest.qWait(30)
        old_scale = v.transform().m11()
        self.assertTrue(v._empty.isHidden())
        t.gallery.collapse.click()
        QTest.qWait(40)
        self.assertGreater(v.transform().m11(), old_scale)
        self.assertTrue(v.mapToScene(v.viewport().rect()).boundingRect().contains(v._pixmap_item.boundingRect()))
        t.actual_button.click()
        self.assertEqual(v.transform().m11(), 1)
        self.assertEqual(t.zoom_percent.text(), "100%")
        t.gallery.collapse.click()
        self.window.resize(1366, 768)
        QTest.qWait(50)
        self.assertEqual(v.transform().m11(), 1)
        t.fit_button.click()
        QTest.qWait(40)
        self.assertTrue(v.mapToScene(v.viewport().rect()).boundingRect().contains(v._pixmap_item.boundingRect()))
        self.assertLess(v.transform().m11(), 1)
        v.clear_display()
        self.assertTrue(v._empty.isVisible())
        self.assertEqual(t.zoom_percent.text(), "—")
        v._empty_button.click()
        self.app.processEvents()
        self.assertTrue(t.btn_connect.isVisible())
        self.assertTrue(t.btn_single.isVisible())
        self.assertTrue(t.btn_snap.isVisible())

    def test_scroll_does_not_change_unfocused_camera_settings(self):
        from PyQt6.QtCore import QPoint, QPointF, Qt
        from PyQt6.QtGui import QWheelEvent
        from PyQt6.QtTest import QTest

        t = self.wheat
        t.settings_button.click()
        QTest.qWait(25)
        t.view.setFocus()
        self.app.processEvents()
        for control, read in ((t.sp_exposure, t.sp_exposure.value),
                              (t.sp_wb_r, t.sp_wb_r.value), (t.cb_wb, t.cb_wb.currentIndex)):
            self.assertFalse(control.hasFocus())
            previous = read()
            event = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(), QPoint(0, -120),
                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                Qt.ScrollPhase.ScrollUpdate, False)
            self.app.sendEvent(control, event)
            self.assertFalse(event.isAccepted())
            self.assertEqual(previous, read())

    def test_long_identifiers_leave_confirm_and_cancel_accessible(self):
        from PyQt6.QtCore import QPoint, QRect
        from PyQt6.QtTest import QTest
        from capture_fixtures import tag_info

        actor = "林长姓名测试甲乙丙丁XYZ"
        write_tag_database(self.root / "field-tags-long.sqlite3", tag_payload(),
                           people=((123456789, actor),))
        self.bar.source.setCurrentIndex(1)
        self.bar.load_file(self.root / "field-tags-long.sqlite3")
        self.reg.name.setText(actor)
        self.reg.submit()
        self.bar.database = replace(self.bar.database, field_count=128456)
        self.bar._summary_text()
        tab = self.wheat
        tab._capacity_timer.stop()
        ref = "RIL-" + "ABCD" * 11
        name = "联合试验" + "Trial" * 11 + "010"
        tab._show_identity(tag_info(name=name, number=ref, group=ref))
        tab.manual_hint.hide()
        tab.banner.present("error", "是否提前结束本行并切换材料？",
                           (ref + "，已保存 1/10。\n") * 5, "提前结束并切换", "保留当前材料")
        for width, height in ((1000, 600), (1210, 670), (1366, 768)):
            with self.subTest(size=(width, height)):
                self.window.resize(width, height)
                QTest.qWait(40)
                self.assertEqual(self.reg.confirm.text(), "U123456789")
                self.assertGreaterEqual(self.reg.confirm.width(), self.reg.confirm.sizeHint().width())
                self.assertFalse(self.window.tabs.tabBar().geometry().intersects(self.bar.geometry()))
                self.assertEqual(tab.material_name.toolTip(), name)
                self.assertIn(ref, tab.lbl_planting_info.text())
                self.assertGreater(tab.banner.note.verticalScrollBar().maximum(), 0)
                self.assertEqual(tab.banner.note.horizontalScrollBar().maximum(), 0)
                for button in (tab.banner.action, tab.banner.cancel, tab.btn_snap):
                    self.assertTrue(button.isVisible())
                    self.assertTrue(tab.rect().contains(QRect(button.mapTo(tab, QPoint()), button.size())))

    def test_disk_error_exposes_retry_and_clears_next_shot(self):
        from qr_frames import SimulatedStream, card
        from PyQt6.QtTest import QTest

        t = self.wheat
        self._start_from_keyboard(t)
        stream = SimulatedStream(t, card("P1"))
        try:
            t.gallery.collapse.click()
            self.assertTrue(pump(lambda: t.btn_snap.isEnabled()))
            with patch.object(t.pipeline, "_saver", side_effect=OSError("模拟磁盘空间不足")):
                t.btn_snap.click()
                self.assertTrue(pump(lambda: t.gallery.retry.isVisible() and t.manual_hint.kind == "error"))
                self.assertIn("模拟磁盘空间不足", t.manual_hint.detail.text())
                self.assertFalse(t.btn_snap.isEnabled())
                self.assertTrue(t.gallery.list.isVisible())
                self.assertEqual(t.gallery.current, (None, ""))
                self.assertEqual(t.spike_panel.workflow.saved_count, 0)
            t.gallery.retry.click()
            self.assertTrue(pump(lambda: t.spike_panel.workflow.saved_count == 1 and not t._pending()))
            QTest.qWait(60)
            self.assertEqual(len(stream.shutters), 1)
            self.assertFalse(t.gallery.retry.isVisible())
            self.assertTrue(t.btn_snap.isEnabled())
            self.assertEqual(t.gallery.current, (1, "side"))
        finally:
            if t.pipeline.has_failures:
                t.gallery.retry_selected()
                pump(lambda: not t._pending())
            t._stream = None

    def test_manual_finish_auto_resets_but_reopening_is_read_only(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from qr_frames import SimulatedStream, card

        self.window.tabs.setCurrentIndex(1)
        t = self.grain
        self._start_from_keyboard(t)
        stream = SimulatedStream(t, card("P1"))
        panel = t.spike_panel
        try:
            for n in range(3):
                self.assertTrue(pump(lambda: t.btn_snap.isEnabled()))
                t.btn_snap.click()
                self.assertTrue(pump(lambda: not t._pending() and panel.workflow.saved_count == n + 1))
            self.assertTrue(panel.auto_reset_pending)
            self.assertIn("自动重置", t.banner.detail.text())
            self.assertEqual(t.banner.action.text(), "选择重拍位置")
            t._refresh_sync_status()
            self.assertIn("统计记录", t.lbl_sync.text())
            self.assertEqual(t.btn_sync_retry.text(), "补传记录")
            self.assertTrue(pump(lambda: not panel.workflow.active and t.le_prefix.isVisible()))
            self.assertEqual(t.le_prefix.text(), "")
            self.assertIn("请输入下一张挂牌号", self.window._right_status.text())
            t.le_prefix.setText("P1")
            QTest.keyClick(t.le_prefix, Qt.Key.Key_Return)
            self.assertTrue(pump(lambda: panel.workflow.is_complete() and t.banner.isVisible()))
            self.assertFalse(t.le_prefix.isVisible())
            self.assertNotIn("请输入下一张挂牌号", self.window._right_status.text())
            self.assertFalse(panel.auto_reset_pending)
            self.assertNotIn("自动重置", t.banner.detail.text())
            self.assertIn("重置", t.banner.detail.text())
            self.assertTrue(t.banner.action.isVisible())
            self.assertFalse(t.btn_snap.isEnabled())
            self.assertEqual(len(stream.shutters), 3)
        finally:
            t._stream = None

    def test_palette_distinguishes_next_pending_saved_and_failed(self):
        from core.spike_workflow import StepStatus
        from ui import style
        from ui.capture_status import COLORS
        from ui.spike_panel import _APPEARANCE

        self.assertEqual(tuple(style.LIGHT[role] for role in
                               (style.ACCENT, style.INK, style.ERROR, style.PROGRESS, style.PROGRESS_BG)),
                         ("#3B63A8", "#2E2F3B", "#9A1F2C", "#897263", "#FEEDDD"))
        self.assertNotIn("@", style.QSS)
        self.assertNotIn("@", style.DARK_QSS)
        self.assertEqual(_APPEARANCE[StepStatus.CURRENT], (style.PRIMARY, style.ON_PRIMARY, "camera"))
        self.assertEqual(_APPEARANCE[StepStatus.SAVING], (style.PROGRESS_BG, style.PROGRESS, "clock"))
        self.assertEqual(_APPEARANCE[StepStatus.PASSED][1:], (style.SUCCESS, "check"))
        self.assertEqual(_APPEARANCE[StepStatus.SAVE_FAILED][1:], (style.ERROR, "warn"))
        self.assertEqual(COLORS["ready"][2], "camera")
        self.assertEqual(COLORS["complete"][1:], (style.SUCCESS, "check"))
        self.assertNotIn(style.SUCCESS, COLORS["ready"])
        self.assertNotIn(style.color(style.SUCCESS), self.reg.manage.styleSheet())
        for colors in (style.LIGHT, style.DARK):
            self.assertEqual(len({colors[role] for role in (style.ACCENT, style.SUCCESS, style.ERROR, style.PROGRESS)}), 4)

        def luminance(rgb):
            values = (v / 255 for v in bytes.fromhex(rgb[1:]))
            linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in values]
            return sum(v * k for v, k in zip(linear, (0.2126, 0.7152, 0.0722)))

        def contrast(a, b):
            low, high = sorted((luminance(a), luminance(b)))
            return (high + 0.05) / (low + 0.05)

        for colors in (style.LIGHT, style.DARK):
            for bg, fg, _ in COLORS.values():
                self.assertGreaterEqual(contrast(colors[bg], colors[fg]), 4.5, (bg, fg))
            for bg, fg, symbol in _APPEARANCE.values():
                if symbol:
                    self.assertGreaterEqual(contrast(colors[bg], colors[fg]), 3, (bg, fg))
            for fg in (style.ACCENT, style.ERROR, style.SUCCESS, style.MUTED, style.INK):
                self.assertGreaterEqual(contrast(colors[fg], colors[style.PAPER]), 4.5, fg)
            for bg in (style.PRIMARY, "@hover", "@pressed", style.DANGER, "@dangerhover", "@dangerpressed"):
                self.assertGreaterEqual(contrast(colors[style.ON_PRIMARY], colors[bg]), 4.5, bg)

    def test_status_actions_do_not_inherit_result_color(self):
        from ui import style

        hint = self.wheat.manual_hint
        self.wheat._capacity_timer.stop()
        hint.present("complete", "已保存", "本行完成", "选择重拍位置")
        self.app.processEvents()
        self.assertEqual(hint.action.property("role"), "primary")
        self.assertIn(style.color(style.SUCCESS_BG), hint.styleSheet())
        self.assertEqual(self.wheat.gallery.retry.property("role"), "primary")
        hint.present("error", "切换材料", "未拍完", "提前结束并切换", "保留当前材料")
        self.assertEqual(hint.action.property("role"), "danger")
        hint.present("error", "读取失败", "请重试", "重新识别")
        self.assertEqual(hint.action.property("role"), "primary")
        hint.present("locked", "保存中", "请稍候")
        self.assertIn(style.color(style.PROGRESS_BG), hint.styleSheet())
        hint.present("locked", "已锁定", "下一张", position_text=True)
        self.assertIn(style.color(style.ACTIVE_BG), hint.styleSheet())

    def test_last_manual_save_is_pending_until_disk_finishes(self):
        from threading import Event
        from core.spike_workflow import StepStatus
        from qr_frames import SimulatedStream, card
        from ui import style

        self.window.tabs.setCurrentIndex(1)
        t = self.grain
        self._start_from_keyboard(t)
        stream = SimulatedStream(t, card("P1"))
        panel = t.spike_panel
        wf = panel.workflow
        entered, release = Event(), Event()
        saver = t.pipeline._saver

        def hold(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("测试未及时释放写入")
            return saver(*args, **kwargs)

        try:
            for n in range(2):
                self.assertTrue(pump(lambda: t.btn_snap.isEnabled()))
                t.btn_snap.click()
                self.assertTrue(pump(lambda: wf.saved_count == n + 1 and not t._pending()))
            with patch.object(t.pipeline, "_saver", side_effect=hold):
                t.btn_snap.click()
                self.assertTrue(pump(lambda: entered.is_set() and wf.steps()[2].status == StepStatus.SAVING))
                self.assertIn(style.color(style.PROGRESS_BG), panel._cells[2].styleSheet())
                self.assertIn(style.color(style.PROGRESS_BG), t.manual_hint.styleSheet())
                self.assertIn(style.color(style.SUCCESS), t.lbl_brisque_last.styleSheet())
                self.assertEqual(wf.saved_count, 2)
                self.assertFalse(t.btn_snap.isEnabled())
                self.assertFalse(panel.auto_reset_pending)
                self.assertNotIn("可拍下一张", self.window._right_status.text())
                self.assertIn("保存", self.window._right_status.text())
                release.set()
                self.assertTrue(pump(lambda: wf.is_complete() and panel.auto_reset_pending))
                self.assertIn(style.color(style.SUCCESS_BG), panel._cells[2].styleSheet())
                self.assertIn(style.color(style.SUCCESS_BG), t.banner.styleSheet())
                self.assertEqual(len(stream.shutters), 3)
        finally:
            release.set()
            pump(lambda: not t._pending())
            t._stream = None

    def test_failed_quality_marks_same_position_for_retry(self):
        from qr_frames import SimulatedStream, card
        from ui import style
        from ui.capture_widget import ImageView

        t = self.wheat
        self._start_from_keyboard(t)
        t.view.show_warning = ImageView.show_warning.__get__(t.view)
        stream = SimulatedStream(t, card("P1"))
        wf = t.spike_panel.workflow
        try:
            self.assertTrue(pump(lambda: t.btn_snap.isEnabled()))
            with patch.object(t.brisque, "score_prepared", return_value=99.9):
                t.btn_snap.click()
                self.assertTrue(pump(lambda: t.view._overlay.isVisible() and not t._pending()))
            self.assertIn(style.color(style.DANGER), t.view._overlay.styleSheet())
            self.assertEqual(t.view._overlay.text().count("重拍"), 1)
            self.assertEqual(t.view._overlay.text().splitlines(), ["质量不合格，未保存", "请调整后重拍"])
            self.assertIn("99.9", t.lbl_brisque_last.text())
            self.assertEqual(wf.saved_count, 0)
            self.assertIn("重拍", t.manual_hint.detail.text())
            self.assertIn("Rep1 正面", t.manual_hint.detail.text())
            self.assertTrue(t.btn_snap.isEnabled())
            t.btn_snap.click()
            self.assertTrue(pump(lambda: wf.saved_count == 1 and not t._pending()))
            self.assertFalse(t.view._overlay.isVisible())
            self.assertEqual(len(stream.shutters), 2)
            self.assertIn("下一张", t.manual_hint.detail.text())
            self.assertIn("Rep1 侧面", t.manual_hint.detail.text())
            self.assertIn(style.color(style.SUCCESS), t.lbl_brisque_last.styleSheet())
        finally:
            t._stream = None

    def test_details_are_read_only_and_never_fire_shutter(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QScrollArea
        from qr_frames import SimulatedStream, card

        t = self.wheat
        self._start_from_keyboard(t)
        stream = SimulatedStream(t, card("P1"))
        try:
            self.assertTrue(pump(lambda: t.btn_snap.isEnabled()))
            self.assertIn("挂牌 P1", t.lbl_planting_info.text())
            self.assertNotIn("群体甲", t.lbl_planting_info.text())
            self.assertNotIn("·", t.manual_hint.title.text())
            self.assertNotIn("RIL12", t.manual_hint.title.text())
            self.assertTrue(self.bar.summary.isHidden())
            self.assertNotIn("/", self.reg.manage.text())
            self.assertIn("有效期至", self.reg.manage.toolTip())
            self.assertFalse(self.bar.source.isEnabled())
            self.assertFalse(self.reg.name.isEnabled())
            for button, value in ((self.bar.database_info, "2026-12-25"), (t.material_info, "群体甲")):
                with self.subTest(button=button.accessibleName()):
                    self.assertTrue(button.isVisible() and button.isEnabled())
                    self.assertIn(value, button.toolTip())
                    for key in (None, Qt.Key.Key_Return, Qt.Key.Key_Space):
                        if key is None:
                            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                        else:
                            button.setFocus(Qt.FocusReason.TabFocusReason)
                            self.app.processEvents()
                            QTest.keyClick(button, key)
                        panel = button.panel
                        self.assertIs(self.app.activePopupWidget(), panel)
                        self.assertTrue(panel.isVisible())
                        area = panel.findChild(QScrollArea)
                        self.assertEqual(area.horizontalScrollBar().maximum(), 0)
                        self.assertEqual(area.verticalScrollBar().maximum(), 0)
                        QTest.keyClick(panel, Qt.Key.Key_Space)
                        t.snap()
                        QTest.keyClick(panel, Qt.Key.Key_Escape)
                        self.assertIsNone(self.app.activePopupWidget())
                        self.assertFalse(panel.isVisible())
                        self.assertFalse(stream.shutters)
                        self.assertEqual(t.spike_panel.workflow.saved_count, 0)
            t.material_info.click()
            panel = t.material_info.panel
            self.app.processEvents()
            shutter = panel.mapFromGlobal(t.btn_snap.mapToGlobal(t.btn_snap.rect().center()))
            self.assertFalse(panel.rect().contains(shutter))
            QTest.mouseClick(panel, Qt.MouseButton.LeftButton, pos=shutter)
            self.assertTrue(pump(lambda: self.app.activePopupWidget() is None))
            self.assertFalse(stream.shutters)
            self.app.processEvents()
            t.view.setFocus()
            self.app.processEvents()
            self.assertTrue(pump(lambda: self.app.activeWindow() is self.window))
            self.assertTrue(t.view.hasFocus())
            self.assertTrue(t.btn_snap.isEnabled())
            QTest.keyClick(t.view, Qt.Key.Key_Space)
            self.assertTrue(pump(lambda: t.spike_panel.workflow.saved_count == 1 and not t._pending()),
                            (stream.shutters, t.view.show_warning.call_args, t._err.call_args))
            self.assertEqual(len(stream.shutters), 1)
        finally:
            if self.app.activePopupWidget():
                self.app.activePopupWidget().close()
            t._stream = None

    def test_details_reject_stale_material_and_database(self):
        from capture_fixtures import tag_info
        from PyQt6.QtWidgets import QScrollArea
        from ui.controls import WrappingLabel

        self.bar.source.setCurrentIndex(1)
        db = self.bar.database_info
        db.click()
        self.assertTrue(db.panel.isVisible())
        self.bar.load_file(self.root / "不存在.sqlite3")
        self.assertIsNone(self.app.activePopupWidget())
        self.assertTrue(db.isHidden())
        self.assertEqual(db.toolTip(), "")
        self.assertTrue(self.bar.summary.isVisible())
        t = self.wheat
        name = "联合试验" * 60
        t._show_identity(tag_info(name=name, number="试验1", group="品种组" * 90))
        button = t.material_info
        button.click()
        self.app.processEvents()
        area = button.panel.findChild(QScrollArea)
        self.assertEqual(area.horizontalScrollBar().maximum(), 0)
        self.assertGreater(area.verticalScrollBar().maximum(), 0)
        self.assertIn(name, [w.text() for w in area.findChildren(WrappingLabel)])
        t._show_identity(tag_info(name="下一份", number="试验2"))
        self.assertIsNone(self.app.activePopupWidget())
        self.assertNotIn(name, button.toolTip())
        self.assertIn("试验2", button.toolTip())
        button.click()
        t._clear_tag_identity()
        self.assertIsNone(self.app.activePopupWidget())
        self.assertTrue(button.isHidden())
        self.assertFalse(button.toolTip())
        self.assertFalse(button.accessibleDescription())

    def test_suppress_zero_counters_keep_actionable_sync_errors(self):
        t = self.wheat
        self._start_from_keyboard(t)
        t._refresh_sync_status()
        self.assertTrue(t.sync_section.isHidden())
        self.assertFalse(t.gallery.summary.isVisible())
        self.assertIn("已保存 0 张", t.gallery.heading.toolTip())
        with patch.object(self.service.outbox, "summary", return_value=(0, "需核对统计记录")):
            t._refresh_sync_status()
            self.assertTrue(t.sync_section.isVisible())
            self.assertIn("需核对", t.lbl_sync.text())
            self.assertTrue(t.btn_sync_retry.isVisible())
        with patch.object(self.service.outbox, "summary", return_value=(8, "")):
            t._refresh_sync_status()
            self.assertEqual(t.lbl_sync.text(), "统计记录待同步 8 条")
            self.assertTrue(t.btn_sync_retry.isVisible())

    def test_compact_missing_positions_preserve_retake_gaps(self):
        from core.spike_workflow import Step
        from ui.capture_status import pending_positions

        wheat = [Step(1, "side"), Step(2, "front"), Step(2, "side"),
                 Step(3, "front"), Step(3, "side"), Step(5, "front")]
        self.assertEqual(pending_positions(wheat), "Rep1 侧面、Rep2–3 正面和侧面、Rep5 正面")
        self.assertEqual(pending_positions([Step(1, ""), Step(3, "")]), "Rep1、Rep3")
        self.assertEqual(pending_positions([Step(x, "") for x in (1, 2, 3)]), "Rep1–3")
