from __future__ import annotations

import threading
import unittest
from unittest.mock import Mock, patch

from test_capture_ui import pump
from test_qr_ui import QApplication, MainWindow, _FakeScorer
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from core.updates import Download, Release
from ui.update_controller import install_blocked


class UpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()):
            self.win = MainWindow()
        self.win.show()
        self.win._cancel_auto_connect()
        self.ui = self.win.updates
        self.ui.available = True
        self.ui.auto.blockSignals(True)
        self.ui.auto.setChecked(True)
        self.ui.auto.blockSignals(False)
        self.a = self.win.wheat_tab
        self.b = self.win.grain_tab
        clean = patch("ui.update_controller.discard_download")
        self.discard = clean.start()
        self.addCleanup(clean.stop)

    def tearDown(self):
        self.win.close()
        self.app.processEvents()

    def test_background_has_no_popup_and_offline_does_not_block_ui(self):
        gate = threading.Event()
        def offline(version):
            gate.wait(2)
            raise OSError("offline")

        with patch("ui.update_controller.check_latest", side_effect=offline) as check:
            self.ui._auto()
            self.ui._auto()
            self.assertTrue(self.ui.busy)
            self.assertFalse(self.ui.box.isVisible())
            self.win.tabs.setCurrentWidget(self.b)
            gate.set()
            self.assertTrue(pump(lambda: not self.ui.busy))
            self.assertFalse(self.ui.box.isVisible())
            self.assertIn("离线", self.ui.message.text())
            check.assert_called_once()
        self.assertTrue(self.win.isVisible())

    def test_download_and_install_are_distinct_and_space_is_never_confirmation(self):
        package = Download(Mock(), "2.10", "d"*64, bytes(64))
        with patch("ui.update_controller.check_latest", return_value=Release("2.10")), patch(
                "ui.update_controller.download", return_value=package) as fetch:
            self.ui._auto()
            self.assertTrue(pump(lambda: not self.ui.busy))
            self.assertIn("2.10", self.ui.button.text())
            self.assertFalse(self.ui.box.isVisible())
            fetch.assert_not_called()
            self.ui.button.click()
            self.ui.action.click()
            self.assertTrue(pump(lambda: self.ui.package is package))
            self.ui.action.setFocus()
            QTest.keyClick(self.ui.action, Qt.Key.Key_Space)
            self.assertTrue(self.win.isVisible())
            self.assertIsNone(self.ui.install)
            self.b.spike_panel.locked = True
            self.ui.action.click()
            self.assertIn("籽粒", self.ui.message.text())
            self.assertIsNone(self.ui.install)
            self.b.spike_panel.locked = False
            self.assertTrue(self.win.isVisible())
            self.ui.action.click()
            self.assertFalse(self.win.isVisible())
            self.assertIs(self.ui.install, package)
            self.discard.assert_not_called()

    def test_install_gates_both_pages_camera_queue_and_failed_local(self):
        self.assertFalse(install_blocked(self.win))
        for tab in self.a, self.b:
            tab._snap_in_flight = True
            self.assertIn("取帧", install_blocked(self.win))
            tab._snap_in_flight = False
        self.win.reporter.failed_local["example"] = 1
        self.assertIn("统计", install_blocked(self.win))
        self.win.reporter.failed_local.clear()
        self.win.handoff.source = self.a
        self.assertIn("切页", install_blocked(self.win))
        self.win.handoff.source = None
        with patch.object(self.win, "pipeline", has_failures=True):
            self.assertIn("失败", install_blocked(self.win))
        with patch.object(self.win, "pipeline", has_failures=False, pending_count=1):
            self.assertIn("保存", install_blocked(self.win))

    def test_normal_exit_never_installs_downloaded_update(self):
        self.ui._finished(Download(Mock(), "2.10", "d"*64, bytes(64)))
        self.win.close()
        self.assertIsNone(self.ui.install)
        self.discard.assert_called_once()

    def test_disable_background_manual_check_remains_available(self):
        self.ui.auto.blockSignals(True)
        self.ui.auto.setChecked(False)
        self.ui.auto.blockSignals(False)
        with patch("ui.update_controller.check_latest", return_value=None) as check:
            self.ui._auto()
            check.assert_not_called()
            self.ui.button.click()
            self.assertTrue(pump(lambda: not self.ui.busy))
            check.assert_called_once()
            self.assertIn("已是最新", self.ui.message.text())
