"""在真正的 Qt 取流线程里模拟同一台相机跨页移动。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from test_capture_ui import pump
from test_qr_ui import MainWindow, QApplication, _FakeScorer
from test_startup_connection import device
from test_stream_worker import _FakeCamera


class Camera(_FakeCamera):
    def __init__(self):
        super().__init__()
        self.device = device("one-physical-camera")
        self.connected = True
        self.overlap = 0
        self.hold = threading.Event()
        self.hold.set()
        self.started = threading.Event()
        self.connect = Mock()
        self.disconnect = Mock(side_effect=self._disconnect)
        self.set_enum = Mock()
        self.set_enum_string = Mock()
        self.set_float = Mock()

    def start_grabbing(self):
        self.overlap += int(self.grabbing)
        super().start_grabbing()

    def grab_frame_bgr(self, timeout_ms=500):
        self.started.set()
        self.hold.wait(3)
        return super().grab_frame_bgr(timeout_ms)

    def get_float(self, name):
        return (7200., 1., 100000.) if name == "ExposureTime" else None

    def get_int(self, name):
        return None

    def get_enum(self, name):
        return 0

    def pixel_format_name(self):
        return "BayerBG8"

    def is_connected(self):
        return self.connected

    def _disconnect(self):
        self.connected = False


class CameraHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()):
            self.win = MainWindow()
        self.win.show()
        self.win._cancel_auto_connect()
        self.a, self.b = self.win.wheat_tab, self.win.grain_tab
        self.cam = self.a.camera = Camera()
        self.a._devices = [device("other"), self.cam.device]
        for tab in self.a, self.b:
            tab._err = Mock()
        self.a._fill_device_info(self.cam.device)
        self.a._update_button_states()

    def tearDown(self):
        self.cam.hold.set()
        pump(lambda: not self.win.handoff.active)
        self.win.close()
        self.app.processEvents()
        self.assertEqual(self.cam.overlap, 0)
        self.cam.connect.assert_not_called()
        self.cam.disconnect.assert_called_once()
        self.a._err.assert_not_called()
        self.b._err.assert_not_called()

    def test_idle_moves_handle_and_params_not_format_directories_or_workflows(self):
        self.assertEqual(self.a.cb_format.currentText(), "PNG")
        self.assertEqual(self.b.cb_format.currentText(), "PNG")
        self.a.cb_format.setCurrentText("TIFF")
        self.a.le_prefix.setText("P123")
        self.b.le_prefix.setText("P456")
        self.win.tabs.setCurrentWidget(self.b)
        self.assertIs(self.b.camera, self.cam)
        self.assertFalse(self.a.camera.is_connected())
        self.assertIsNone(self.b._stream)
        self.assertTrue(self.b.btn_stream.isEnabled())
        self.assertFalse(self.a.btn_disconnect.isEnabled())
        self.assertEqual(self.b.lst_devices.currentRow(), 1)
        self.assertIn(self.cam.device.serial, self.b.lbl_serial.text())
        self.assertEqual(self.b.sp_exposure.value(), 7200)
        self.assertEqual(self.b.cb_format.currentText(), "PNG")
        self.assertEqual(self.b.le_prefix.text(), "P456")
        self.win.tabs.setCurrentWidget(self.a)
        self.assertIs(self.a.camera, self.cam)
        self.assertEqual(self.a.le_prefix.text(), "P123")
        self.assertEqual(self.a.cb_format.currentText(), "TIFF")
        self.cam.set_float.assert_not_called()
        self.cam.disconnect.assert_not_called()

    def test_power_requests_follow_automatic_start_handoff_and_close(self):
        events = []

        def acquire(cleanup):
            events.append("on")
            cleanup.callback(events.append, "off")
            return True

        with patch("ui.stream_worker.request_capture_power", acquire):
            self.a.btn_single.click()
            self.assertEqual(self.cam.calls, ["start", "stop"])
            self.assertEqual(events, [])
            self.win._auto_stream_target = self.a
            self.win._start_auto_stream()
            self.assertTrue(pump(lambda: self.a._stream.latest_frame is not None))
            self.assertEqual(events, ["on"])
            self.win.tabs.setCurrentWidget(self.b)
            self.assertTrue(pump(lambda: self.b._latest_preview_bgr is not None))
            self.assertEqual(events, ["on", "off", "on"])
            self.win.close()
            self.assertEqual(events, ["on", "off", "on", "off"])

    def test_power_warning_does_not_stop_stream_or_open_dialog(self):
        with patch("ui.stream_worker.request_capture_power", return_value=False):
            self.a.btn_stream.click()
            self.assertTrue(pump(lambda: self.a._latest_preview_bgr is not None))
            self.assertIn("防睡眠", self.win.statusBar().currentMessage())
            self.assertTrue(self.cam.grabbing)
            self.a._err.assert_not_called()
            self.a.btn_stream.click()

    @unittest.skipUnless(sys.platform == "win32" and os.environ.get("GITHUB_ACTIONS") == "true",
                         "仅在可读取 powercfg 的 Windows CI 运行")
    def test_windows_system_and_display_requests_during_live_stream(self):
        def count_requests():
            # 只统计本程序的申请理由，避免在公开日志中打印系统的其他进程。
            result = subprocess.check_output(["powercfg.exe", "/requests"], timeout=15)
            return result.replace(b"\x00", b"").count(b"RGB Capture")

        idle = count_requests()
        self.a.btn_stream.click()
        self.assertTrue(pump(lambda: self.a._latest_preview_bgr is not None))
        active = count_requests()
        self.a.btn_disconnect.click()
        stopped = count_requests()
        print(f"RGB Capture powercfg /requests: idle={idle}, active={active}, disconnected={stopped}")
        self.assertGreaterEqual(active, idle + 2)
        self.assertEqual(stopped, idle)

    @unittest.skipUnless(sys.platform == "darwin", "需要 macOS IOKit")
    def test_mac_sleep_requests_follow_the_active_camera(self):
        def requests():
            listing = subprocess.check_output(["/usr/bin/pmset", "-g", "assertions"], timeout=10)
            return sum(b"RGB Capture streaming" in line and f"pid {os.getpid()}(".encode() in line
                       for line in listing.splitlines())

        idle = requests()
        self.a.btn_stream.click()
        self.assertTrue(pump(lambda: self.a._latest_preview_bgr is not None))
        self.assertTrue(pump(lambda: requests() == idle + 2))
        self.win.tabs.setCurrentWidget(self.b)
        self.assertTrue(pump(lambda: self.b._latest_preview_bgr is not None))
        self.assertTrue(pump(lambda: requests() == idle + 2))
        self.b.btn_disconnect.click()
        self.assertTrue(pump(lambda: requests() == idle))

    def test_stream_restarts_with_destination_calibration_and_no_stale_preview(self):
        self.a.start_streaming()
        self.assertTrue(pump(lambda: self.a._latest_preview_bgr is not None))
        old_worker = self.a._stream
        self.win.tabs.setCurrentWidget(self.b)
        self.assertTrue(pump(lambda: self.b._latest_preview_bgr is not None))
        self.assertIs(self.b.camera, self.cam)
        self.assertIs(self.b._stream._correction, self.b.correction)
        self.assertIsNot(old_worker, self.b._stream)
        self.assertIsNone(self.a._latest_preview_bgr)
        self.assertIsNone(self.a._stream)
        self.assertEqual(self.cam.calls[:3], ["start", "stop", "start"])
        self.cam.disconnect.assert_not_called()
        self.win.tabs.setCurrentWidget(self.a)
        self.assertTrue(pump(lambda: self.a._latest_preview_bgr is not None))
        self.assertIs(self.a._stream._correction, self.a.correction)
        self.assertIsNone(self.b._stream)

    def test_delayed_read_and_rapid_switches_follow_last_page(self):
        self.cam.hold.clear()
        self.a.start_streaming()
        self.assertTrue(pump(self.cam.started.is_set))
        self.win.tabs.setCurrentWidget(self.b)
        self.assertTrue(self.win.handoff.active)
        self.assertFalse(self.b.btn_connect.isEnabled())
        self.assertFalse(self.b.btn_snap.isEnabled())
        self.assertIsNone(self.b._stream)
        self.win.tabs.setCurrentWidget(self.a)
        self.cam.hold.set()
        self.assertTrue(pump(lambda: not self.win.handoff.active and self.a._latest_preview_bgr is not None))
        self.assertIs(self.a.camera, self.cam)
        self.assertIsNone(self.b._stream)
        self.assertEqual(self.cam.calls.count("start"), 2)

    def test_wait_for_shutter_then_handoff_without_reopening(self):
        self.a._snap_in_flight = True
        self.win.tabs.setCurrentWidget(self.b)
        self.assertTrue(self.win.handoff.active)
        self.assertIs(self.a.camera, self.cam)
        self.assertFalse(self.b.isEnabled())
        self.a._snap_in_flight = False
        self.assertTrue(pump(lambda: self.b.camera is self.cam))
        self.assertTrue(self.b.isEnabled())

    def test_pending_startup_stream_follows_page_once(self):
        self.win._auto_stream_target = self.a
        self.win._auto_stream_timer.start(100)
        self.win.tabs.setCurrentWidget(self.b)
        self.win._start_auto_stream()
        self.assertTrue(pump(lambda: self.b._latest_preview_bgr is not None))
        self.assertEqual(self.cam.calls.count("start"), 1)
        self.assertIsNone(self.a._stream)

    def test_close_while_draining_does_not_reopen_camera(self):
        self.cam.hold.clear()
        self.a.start_streaming()
        self.assertTrue(pump(self.cam.started.is_set))
        self.win.tabs.setCurrentWidget(self.b)
        self.win.close()
        self.cam.hold.set()
        self.assertTrue(pump(lambda: not self.win.isVisible()))
        self.assertEqual(self.cam.calls, ["start", "stop"])

    def test_new_page_must_scan_again_and_locked_progress_survives_return(self):
        from dataclasses import replace
        from datetime import datetime
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from capture_fixtures import tag_payload, write_tag_database
        from core.offline_tags import OfflineTagDatabase
        from device_fixtures import LabDevice
        from qr_frames import card
        from test_acquisition_metadata import sample_frame

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        lab = LabDevice()
        self.win.reporter.device = lab.client
        db = OfflineTagDatabase.open(write_tag_database(
            root / "field-tags.sqlite3", tag_payload(entry=1, number="A"),
            tag_payload(entry=2, number="B")))
        for tab in (self.a, self.b):
            tab._device = lab.client
            tab._append_capture_log = Mock()
            tab._save_root = tab._save_dir = root / tab.mode
            tab.set_registration({"id": 1, "display_name": "张三"})
            tab.set_tag_source(True, db, None)
            tab.btn_prefix_qr.click()
        image = card("P1")
        grab = self.cam.grab_frame_bgr

        def capture(timeout_ms):
            _, number = grab(timeout_ms)
            return image.copy(), number

        self.cam.grab_frame_bgr = capture
        self.cam.copy_frame_metadata = lambda number: replace(
            sample_frame(), frame_number=number, received_at=datetime.now().astimezone().isoformat())
        self.a.start_streaming()
        self.assertTrue(pump(lambda: self.a.btn_snap.isEnabled(), timeout=7),
                        self.a.banner.detail.text())
        self.assertEqual(self.a._active_field_tag_code, "P1")
        self.a.btn_snap.click()
        self.assertTrue(pump(lambda: not self.a._pending() and self.a.spike_panel.locked))
        self.assertEqual(len(list((root / "wheat").rglob("*.png"))), 1)
        step = self.a.spike_panel.workflow.current_step()
        image = card()
        self.win.tabs.setCurrentWidget(self.b)
        self.assertTrue(pump(lambda: self.b._latest_preview_bgr is not None))
        self.assertFalse(self.b.btn_snap.isEnabled())
        self.assertIsNone(self.b._active_field_tag_code)
        image = card("P2")
        self.assertTrue(pump(lambda: self.b.btn_snap.isEnabled(), timeout=7),
                        self.b.banner.detail.text())
        self.assertEqual(self.b._active_field_tag_code, "P2")
        image = card()
        self.win.tabs.setCurrentWidget(self.a)
        self.assertTrue(pump(lambda: self.a._latest_preview_bgr is not None))
        self.assertFalse(self.a.btn_snap.isEnabled())
        image = card("P1")
        self.assertTrue(pump(lambda: self.a.btn_snap.isEnabled(), timeout=7))
        self.assertEqual(self.a._active_field_tag_code, "P1")
        self.assertEqual(self.a.spike_panel.workflow.current_step(), step)
        self.assertEqual(len(list(root.rglob("*.png"))), 1)
        self.assertEqual(lab.actions, [])
