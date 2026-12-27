"""三个外观共用相机和采集流程。临时偏好与模拟取流不会访问系统相机或真实账号。"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from capture_fixtures import tag_payload, write_tag_database
from core.progress_sync import SyncService
from device_fixtures import LabDevice
from test_capture_ui import pump
from test_qr_ui import QApplication, QT_AVAILABLE, _FakeScorer

if QT_AVAILABLE:
    from PyQt6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
    from PyQt6.QtGui import QMouseEvent
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QSplitter
    from qr_frames import SimulatedStream, card, feed
    from ui import style
    from ui.appearance import NAMES, PREFERENCE, install, preferred
    from ui.classic.style import DARK_QSS as CLASSIC_QSS
    from ui.main_window import MainWindow


@unittest.skipUnless(QT_AVAILABLE, "需要 PyQt6")
class AppearanceFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.previous_palette = cls.app.palette()
        cls.previous_sheet = cls.app.styleSheet()
        cls.previous_theme = cls.app.property("captureAppearance")
        if not cls.previous_sheet:
            cls.app.setStyle("Fusion")

    @classmethod
    def tearDownClass(cls):
        # 后续独立测试直接创建采集页，应恢复进入本组时的全局样式。
        cls.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if cls.previous_theme in NAMES:
            install(cls.previous_theme)
        if cls.app.styleSheet() != cls.previous_sheet:
            cls.app.setStyleSheet(cls.previous_sheet)
        cls.app.setPalette(cls.previous_palette)
        cls.app.setProperty("captureAppearance", cls.previous_theme)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lab = LabDevice()
        self.settings = QSettings(str(self.root / "local.ini"), QSettings.Format.IniFormat)
        self.settings.setValue("updates/check", False)
        write_tag_database(self.root / "field-tags-1.sqlite3",
                           tag_payload(entry=1, number="JM22", row="126", name="济麦22"),
                           tag_payload(entry=2, number="ND3097", row="127", name="农大3097"),
                           people=((12, "林示例"),))
        self.window = None
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.close_window)

    def open_window(self):
        service = SyncService(self.root / "queue", start=False, device=self.lab.client, transport=Mock())
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()), \
                patch("ui.main_window.ROOT_USER", self.root):
            self.window = w = MainWindow(reporter=service, settings=self.settings)
        for page in (w.wheat_tab, w.grain_tab):
            page._append_capture_log = Mock()
            page._err = Mock()
            page._save_dir = page._save_root = self.root / page.mode
        w.resize(1366, 768)
        w.show()
        w.activateWindow()
        w._cancel_auto_connect()
        QTest.qWait(40)
        return w

    def close_window(self):
        w = self.window
        if w is not None:
            for page in (w.wheat_tab, w.grain_tab):
                if isinstance(page._stream, SimulatedStream):
                    page._stream = None
                for e in list(page.gallery.entries.values()):
                    if e.state == "failed":
                        page.pipeline.retry(e.key)
                pump(lambda: not page._pending())
            w.close()
            w.deleteLater()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.window = None
            install("light")

    def register(self):
        w = self.open_window()
        w.tag_source.source.setCurrentIndex(1)
        reg = w.tag_source.registration
        reg.name.setText("林示例")
        reg.submit()
        self.assertTrue(pump(lambda: w.wheat_tab._person is not None))
        return w

    def select(self, key):
        w = self.window
        menu = w.appearance_menu

        def bounds():
            return (menu.button.geometry(), w.tabs.tabBar().geometry(), w.tag_source.geometry())

        def positioned():
            return (not menu.reflow.isActive() and w.tag_source.isVisible()
                    and menu.button.isVisible())

        # 调用者可能刚刚改变窗口大小，先让页眉完成重排。
        self.assertTrue(pump(positioned), bounds())
        rect, tabs, source = bounds()
        self.assertFalse(rect.intersects(tabs) or rect.intersects(source), bounds())
        # 离屏 QTest 的 click 不会移动系统光标。先移到入口，避免上个窗口
        # 的光标还停在同一菜单项上，导致 Qt 把下一次点击当作关闭菜单。
        QTest.mouseMove(menu.button, menu.button.rect().center())
        QTest.mouseClick(menu.button, Qt.MouseButton.LeftButton)
        self.assertTrue(pump(menu.menu.isVisible))
        self.assertTrue(menu.actions[w.appearance].isChecked())
        at = menu.menu.actionGeometry(menu.actions[key]).center()
        self.assertEqual(menu.menu.actionAt(at), menu.actions[key])
        # Windows 无交互桌面时，QTest.mouseMove 通过系统光标异步投递，
        # 可能没有任何移动事件。给弹出菜单投递一段带全局坐标的真实移动轨迹。
        for dx in range(16, -1, -2):
            pt = at - QPoint(dx, 0)
            move = QMouseEvent(QEvent.Type.MouseMove, QPointF(pt),
                               QPointF(menu.menu.mapToGlobal(pt)), Qt.MouseButton.NoButton,
                               Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            self.app.sendEvent(menu.menu, move)
        self.assertEqual(menu.menu.activeAction(), menu.actions[key])
        QTest.mouseClick(menu.menu, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
        # 旧位置即使只维持一帧也不能挡住页签或数据源。等待布局事件处理完成，
        # Windows 在切换大样式表时单次重绘就可能超过 35 ms。
        if menu.button.isVisible():
            rect, tabs, source = bounds()
            self.assertFalse(rect.intersects(tabs) or rect.intersects(source), bounds())
        self.assertTrue(pump(lambda: not menu.menu.isVisible() and positioned()), bounds())
        self.assertFalse(menu.menu.isVisible())
        self.assertEqual(w.appearance, key, w.statusBar().currentMessage())
        self.assertEqual([name for name, item in menu.actions.items() if item.isChecked()], [key])
        self.assertTrue(w.tag_source.isVisible() and menu.button.isVisible())
        self.assertFalse(menu.button.geometry().intersects(w.tabs.tabBar().geometry()))
        self.assertFalse(menu.button.geometry().intersects(w.tag_source.geometry()))
        self.assertEqual(w.updates.button.parentWidget(), w.statusBar())
        self.assertTrue(w.updates.button.isVisible())


class AppearanceTests(AppearanceFixture):
    def test_preference_reopens_all_three_layouts_and_rejects_bad_value(self):
        self.assertEqual(preferred(self.settings), "light")
        self.settings.setValue(PREFERENCE, "not-a-theme")
        w = self.open_window()
        self.assertEqual(w.appearance, "light")
        self.assertFalse(w.set_appearance("not-a-theme"))
        self.assertEqual([a.text() for a in w.appearance_menu.menu.actions()], list(NAMES.values()))
        for key in ("dark", "classic", "light"):
            self.select(key)
            self.close_window()
            stored = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
            self.assertEqual(preferred(stored), key)
            self.assertEqual(sorted(stored.allKeys()), sorted([PREFERENCE, "updates/check"]))
            self.assertFalse(stored.value("updates/check", type=bool))
            w = self.open_window()
            self.assertEqual(w.appearance, key)
            self.assertEqual(self.app.styleSheet(), {"light": style.QSS, "dark": style.DARK_QSS,
                                                      "classic": CLASSIC_QSS}[key])
            for p in (w.grain_tab, w.wheat_tab):
                self.assertEqual(p.classic, key == "classic")
                self.assertEqual(p._capture_splitter.orientation(),
                                 Qt.Orientation.Vertical if p.classic else Qt.Orientation.Horizontal)
                self.assertEqual(len(p.findChildren(QSplitter)), 1)
                self.assertEqual(hasattr(p, "settings_button"), not p.classic)

    def test_qr_locked_row_keeps_same_session_and_next_side_through_live_switches(self):
        w = self.register()
        w.resize(1000, 600)
        t = w.wheat_tab
        frame = card("P1")
        stream = SimulatedStream(t, frame)
        t.camera.set_float = Mock()
        t.cb_sound.setChecked(True)
        t._play_save_sound = Mock()
        t.cb_save_raw.setChecked(True)
        t.sp_brisque_threshold.setValue(49.5)
        t.sp_exposure.setValue(1600)
        t.btn_prefix_qr.click()
        feed(t, frame)
        wf = t.spike_panel.workflow
        self.assertTrue(pump(lambda: wf.active and t.btn_snap.isEnabled()))
        t.btn_snap.click()
        self.assertTrue(pump(lambda: wf.saved_count == 1 and not t._pending()))
        stamp = (wf.session_id, t._row_storage, t._qr_info, t.camera, t._stream, t.auto,
                 t.pipeline, t._save_dir, w.updates, w.tag_source.database)
        for key in ("dark", "classic", "light", "classic", "dark"):
            feed(t, frame)
            self.select(key)
            self.assertEqual((wf.session_id, t._row_storage, t._qr_info, t.camera, t._stream,
                              t.auto, t.pipeline, t._save_dir, w.updates, w.tag_source.database), stamp)
            self.assertIs(wf, t.spike_panel.workflow)
            self.assertIs(t.auto.bar, t.banner)
            self.assertIs(t.auto.panel, t.spike_panel)
            self.assertEqual(w.tag_source.registration.person, {"id": 12, "display_name": "林示例"})
            self.assertFalse(w.tag_source.source.isEnabled())
            self.assertFalse(w.tag_source.registration.name.isEnabled())
            self.assertTrue(t.btn_prefix_qr.isChecked() and t.spike_panel.locked)
            self.assertEqual(len(stream.shutters), 1)
            self.assertEqual(wf.current_step().side, "side")
            self.assertTrue(t.cb_sound.isChecked() and t.cb_save_raw.isChecked())
            self.assertEqual(t.sp_brisque_threshold.value(), 49.5)
            self.assertEqual(t.sp_exposure.value(), 1600)
            t.camera.set_float.assert_not_called()
            self.assertEqual(len(t.gallery.entries), 1)
            feed(t, frame)
            self.assertTrue(pump(t.btn_snap.isEnabled))
        t.view.setFocus()
        QTest.keyClick(t.view, Qt.Key.Key_Space)
        self.assertTrue(pump(lambda: wf.saved_count == 2 and not t._pending()))
        self.assertEqual(len(stream.shutters), 2)
        self.assertEqual(len(list(t._save_dir.glob("*.png"))), 2)
        self.assertFalse(self.lab.actions)
        t._err.assert_not_called()

    def test_classic_manual_grain_continues_and_restores_draft_on_other_tab(self):
        self.settings.setValue(PREFERENCE, "classic")
        w = self.register()
        w.wheat_tab.le_prefix.setText("P2")
        w.tabs.setCurrentIndex(1)
        t = w.grain_tab
        stream = SimulatedStream(t, card("P1"))
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        wf = t.spike_panel.workflow
        self.assertTrue(pump(lambda: wf.active and t.btn_snap.isEnabled()))
        t.btn_snap.click()
        self.assertTrue(pump(lambda: wf.saved_count == 1 and not t._pending()))
        self.select("dark")
        self.assertIs(t, w.tabs.currentWidget())
        self.assertIs(t.spike_panel.workflow, wf)
        self.assertEqual(w.wheat_tab.le_prefix.text(), "P2")
        self.assertIn("Rep2", t.manual_hint.detail.text())
        self.assertIn(style.color(style.SUCCESS_BG), t.spike_panel._cells[0].styleSheet())
        self.assertEqual(len(t.spike_panel._cells), 3)
        self.select("classic")
        self.assertEqual(len(stream.shutters), 1)
        self.assertTrue(w.tag_source.offline)
        self.assertTrue(t.btn_prefix_manual.isChecked())
        self.assertEqual(wf.current_step().rep, 2)
        QTest.keyClick(t.view, Qt.Key.Key_Space)
        self.assertTrue(pump(lambda: wf.saved_count == 2 and not t._pending()))
        self.assertEqual(len(stream.shutters), 2)
        self.assertEqual(w.wheat_tab.le_prefix.text(), "P2")

    def test_menu_keyboard_dismissal_and_modern_theme_keep_zoom_and_raw_frame(self):
        w = self.register()
        t = w.wheat_tab
        stream = SimulatedStream(t, card("P1", width=1500, height=900))
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        self.assertTrue(pump(lambda: t.btn_snap.isEnabled()))
        t._show_preview_frame(stream.frame)
        t.view.zoom_actual()
        frame = t.view._pixmap_item.pixmap().toImage()
        zoom = t.view.transform()
        t.view.setFocus()
        menu = w.appearance_menu
        QTest.keyClick(t.view, Qt.Key.Key_T, Qt.KeyboardModifier.AltModifier)
        self.assertTrue(pump(menu.menu.isVisible))
        QTest.keyClick(menu.menu, Qt.Key.Key_Escape)
        self.assertTrue(pump(lambda: not menu.menu.isVisible()))
        self.assertEqual(w.appearance, "light")
        self.assertFalse(self.settings.contains(PREFERENCE))
        QTest.mouseClick(menu.button, Qt.MouseButton.LeftButton)
        QTest.keyClick(menu.menu, Qt.Key.Key_Down)
        QTest.keyClick(menu.menu, Qt.Key.Key_Return)
        QTest.qWait(65)
        self.assertEqual(w.appearance, "dark")
        self.assertEqual(zoom, t.view.transform())
        self.assertEqual(frame, t.view._pixmap_item.pixmap().toImage())
        self.assertEqual(t.view.backgroundBrush().color().name().upper(), style.DARK[style.CANVAS])
        self.assertIn(style.DARK[style.ACTIVE_BG], t.manual_hint.styleSheet())
        self.assertEqual(len(stream.shutters), 0)
        self.assertTrue(t.btn_snap.isEnabled())

    def test_menu_space_and_dismissal_do_not_trigger_a_shot(self):
        w = self.register()
        t = w.wheat_tab
        stream = SimulatedStream(t, card("P1"))
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        self.assertTrue(pump(t.btn_snap.isEnabled))
        menu = w.appearance_menu
        for key in ("classic", "dark", "light"):
            self.select(key)
            t.view.setFocus()
            QTest.mouseClick(menu.button, Qt.MouseButton.LeftButton)
            self.assertTrue(pump(menu.menu.isVisible))
            QTest.keyClick(menu.menu, Qt.Key.Key_Space)
            if menu.menu.isVisible():
                QTest.keyClick(menu.menu, Qt.Key.Key_Escape)
            self.assertTrue(pump(lambda: not menu.menu.isVisible()))
            self.assertEqual(w.appearance, key)
            QTest.mouseClick(menu.button, Qt.MouseButton.LeftButton)
            self.assertTrue(pump(menu.menu.isVisible))
            shutter = t.btn_snap.mapToGlobal(t.btn_snap.rect().center())
            outside = menu.menu.mapFromGlobal(shutter)
            self.assertFalse(menu.menu.rect().contains(outside))
            QTest.mousePress(menu.menu, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier, outside)
            self.assertTrue(pump(lambda: not menu.menu.isVisible()))
            QTest.mouseRelease(t.btn_snap, Qt.MouseButton.LeftButton)
            QTest.qWait(35)
            self.assertEqual(len(stream.shutters), 0)
            self.assertTrue(t.btn_snap.isEnabled())
        self.assertTrue(pump(lambda: self.app.activeWindow() is w))
        QTest.keyClick(t.view, Qt.Key.Key_Space)
        self.assertTrue(pump(lambda: t.spike_panel.workflow.saved_count == 1 and not t._pending()))
        self.assertEqual(len(stream.shutters), 1)

    def test_pending_save_protects_layout_and_allows_color_change(self):
        w = self.register()
        t = w.wheat_tab
        stream = SimulatedStream(t, card("P1"))
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        self.assertTrue(pump(t.btn_snap.isEnabled))
        gate, busy = threading.Event(), threading.Event()
        save = t.pipeline._saver

        def hold(*args, **kwargs):
            busy.set()
            if not gate.wait(15):
                raise TimeoutError("未释放测试写入")
            return save(*args, **kwargs)

        with patch.object(t.pipeline, "_saver", side_effect=hold):
            try:
                t.btn_snap.click()
                self.assertTrue(pump(lambda: busy.is_set() and not t._snap_in_flight))
                self.assertFalse(w.set_appearance("classic"))
                self.assertEqual(w.appearance, "light")
                self.assertFalse(self.settings.contains(PREFERENCE))
                self.assertIn("保存", w.statusBar().currentMessage())
                self.select("dark")
                self.assertIn(style.DARK[style.PROGRESS_BG], t.spike_panel._cells[0].styleSheet())
                self.assertEqual(t.spike_panel.workflow.saved_count, 0)
            finally:
                gate.set()
            self.assertTrue(pump(lambda: not t._pending()))
        self.assertEqual(t.spike_panel.workflow.saved_count, 1)
        self.assertEqual(len(stream.shutters), 1)
        self.select("classic")
        self.assertEqual(t.spike_panel.workflow.saved_count, 1)

    def test_write_failure_keeps_recovery_button_until_retry(self):
        w = self.register()
        t = w.wheat_tab
        stream = SimulatedStream(t, card("P1"))
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        self.assertTrue(pump(t.btn_snap.isEnabled))
        wf = t.spike_panel.workflow
        with patch.object(t.pipeline, "_saver", side_effect=OSError("模拟写入失败")):
            t.btn_snap.click()
            self.assertTrue(pump(lambda: t.pipeline.has_failures and t.gallery.retry.isVisible()))
        self.select("dark")
        retry = t.gallery.retry
        self.assertFalse(w.set_appearance("classic"))
        self.assertIs(t.gallery.retry, retry)
        self.assertEqual(w.appearance, "dark")
        self.assertEqual(preferred(self.settings), "dark")
        self.assertIn("重试", w.statusBar().currentMessage())
        self.assertFalse(t.btn_snap.isEnabled())
        self.assertEqual(wf.saved_count, 0)
        retry.click()
        self.assertTrue(pump(lambda: wf.saved_count == 1 and not t._pending()))
        self.select("classic")
        self.assertIs(t.spike_panel.workflow, wf)
        self.assertEqual(len(stream.shutters), 1)
        self.assertEqual(len(list(t._save_dir.glob("*.png"))), 1)

    def test_classic_returns_to_original_columns_and_processing_parameters(self):
        self.settings.setValue(PREFERENCE, "classic")
        w = self.register()
        t = w.wheat_tab
        t.cb_rotate.setCurrentIndex(t.cb_rotate.findData(90))
        t.cb_format.setCurrentText("TIFF")
        t.cb_wb.setCurrentIndex(t.cb_wb.findData("Continuous"))
        t.sp_brisque_threshold.setValue(54.5)
        # 与真实流程一致，先让刚改动的参数控件完成排版，再模拟异步返回的评分。
        # 否则 Qt 会合并两次排版，首帧就使用隐藏评分标签的新字号。
        for _ in range(5):
            self.app.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            self.app.processEvents()
        t.lbl_brisque_last.setText("示例照片  54.6")
        t._set_score_color(False)
        QTest.qWait(50)

        def layout():
            return (t._capture_splitter.sizes(), t.view.geometry(), t.param_tabs.geometry(),
                    t.btn_snap.geometry(), t.gallery.geometry(), t.btn_refresh.geometry())

        original = layout()
        self.select("light")
        self.assertEqual(t.cb_rotate.currentData(), 90)
        self.assertEqual(t.cb_format.currentText(), "TIFF")
        self.assertEqual(t.cb_wb.currentData(), "Continuous")
        self.select("classic")
        self.assertEqual(layout(), original)
        t.param_tabs.setCurrentIndex(1)
        self.assertEqual(t.lbl_brisque_last.text(), "示例照片  54.6")
        self.assertIn("#ef5350", t.lbl_brisque_last.styleSheet())
        self.assertEqual(t.sp_brisque_threshold.value(), 54.5)
        self.select("dark")
        self.select("classic")
        self.assertEqual(t.param_tabs.currentIndex(), 1)
        self.assertIn("#ef5350", t.lbl_brisque_last.styleSheet())
        self.assertEqual(t.cb_format.currentText(), "TIFF")
        self.assertEqual(w.tag_source.registration.person["id"], 12)
        self.assertFalse(self.lab.actions)

    def test_layout_defers_during_lookup_reset_and_camera_handoff(self):
        w = self.register()
        t = w.wheat_tab
        original = (w.tag_source, t.gallery, t.view, t.spike_panel, t.auto.scanner)
        for target, name, value in (
                (t, "_qr_request_pending", True), (t.auto, "_inspection", object()),
                (w.tag_source.registration, "_query", object()), (w.handoff, "source", t),
                (t, "_snap_in_flight", True)):
            with self.subTest(state=name), patch.object(target, name, value):
                self.assertFalse(w.set_appearance("classic"))
        timer = t.spike_panel._reset_timer
        timer.start(30000)
        try:
            self.assertFalse(w.set_appearance("classic"))
        finally:
            timer.stop()
        from ui.layout_switch import blocked
        self.assertEqual(blocked(w), "")
        self.assertEqual(original, (w.tag_source, t.gallery, t.view, t.spike_panel, t.auto.scanner))
        self.assertFalse(self.settings.contains(PREFERENCE))
        self.select("classic")

    def test_aborted_preparation_keeps_original_controls_and_filters(self):
        w = self.register()
        old = (w.wheat_tab.view, w.wheat_tab.gallery, w.grain_tab.view, w.tag_source)
        from ui.classic import layout
        first = layout.build

        def interrupt_second(tab, host):
            if tab.mode == "grain":
                raise RuntimeError("模拟第二页初始化失败")
            first(tab, host)

        with patch.object(layout, "build", side_effect=interrupt_second), self.assertLogs("ui.main_window"):
            self.assertFalse(w.set_appearance("classic"))
        QTest.qWait(30)
        self.assertFalse(self.settings.contains(PREFERENCE))
        self.assertEqual(w.appearance, "light")
        self.assertEqual(old, (w.wheat_tab.view, w.wheat_tab.gallery, w.grain_tab.view, w.tag_source))
        self.assertFalse(w.wheat_tab.gallery._closed)
        self.assertTrue(w.tag_source.registration.name.isVisible())
        self.select("classic")
        self.assertTrue(w.wheat_tab.classic)
        self.assertFalse(self.lab.actions)
