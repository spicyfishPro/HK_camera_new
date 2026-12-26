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

    def setUp(self):
        from ui.main_window import MainWindow
        from ui.style import build_dark_palette, DARK_QSS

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
        self.app.setStyle("Fusion")
        self.app.setPalette(build_dark_palette())
        self.app.setStyleSheet(DARK_QSS)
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
        self.window.close()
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
        self.assertEqual(observed, [(None, False, 3), ("张三 · U7", True)])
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
        from ui.device_access import DeviceDialog

        dlg = DeviceDialog(self.service, self.window)
        dlg.show()
        self.app.processEvents()
        self.assertIn("一号测试机", dlg.status.text())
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
