import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

from capture_fixtures import tag_payload, write_tag_database
from core.acquisition_metadata import FrameSnapshot
from core.progress_sync import SyncService
from test_acquisition_metadata import sample_frame, xmp_json
from test_capture_ui import pump
from test_qr_ui import QT_AVAILABLE, QApplication, _FakeScorer


@unittest.skipUnless(QT_AVAILABLE, "需要 PyQt6")
class OfflineUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from ui.main_window import MainWindow

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = SyncService(self.root / "queue", transport=Mock(), start=False)
        self.db = write_tag_database(
            self.root / "field-tags-20261225.sqlite3",
            tag_payload(entry=1, number="RIL8", row="001"),
            tag_payload(entry=2, ck=True),
            dict(tag_payload(entry=3, number="外01", group="测试外部批次", row="01-A01"),
                 source_reference={"kind": "external"}, section=None),
        )
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()), \
                patch("ui.main_window.ROOT_USER", self.root):
            self.window = MainWindow(reporter=self.service)
        self.bar = self.window.tag_source
        self.tab = self.window.wheat_tab
        self.grain = self.window.grain_tab
        for tab in (self.tab, self.grain):
            tab._save_root = tab._save_dir = self.root / tab.mode
            tab._request_field_tag_api = Mock()
            tab.view.show_warning = Mock()
            tab._append_capture_log = Mock()
            tab._err = Mock()

    def tearDown(self):
        pump(lambda: self.window.pipeline.pending_count == 0)
        self.window.close()
        self.app.processEvents()
        self.tmp.cleanup()

    def offline(self, uid=7):
        self.bar.source.setCurrentIndex(1)
        self.assertTrue(self.service.offline)
        self.bar.photographer.setCurrentIndex(self.bar.photographer.findData(uid))

    @staticmethod
    def reset(tab):
        tab.spike_panel.workflow.reset()
        tab._on_workflow_state_changed(False)

    def test_shared_mode_and_account_required_no_key_or_http(self):
        self.assertFalse(self.bar.offline)
        self.tab.le_bearer_key.setText("previous-key")
        self.tab._register_progress_key()
        self.bar.source.setCurrentIndex(1)
        self.assertIsNone(self.bar.photographer.currentData())
        self.assertFalse(self.service.keys)
        self.assertIn("2026-12-25", self.bar.summary.text())
        for tab in (self.tab, self.grain):
            self.assertEqual(tab.le_bearer_key.text(), "")
            self.assertTrue(tab.le_bearer_key.isHidden())
            tab.le_prefix.setText(" p1 ")
            tab._on_workflow_start_requested()
            self.assertFalse(tab.spike_panel.workflow.active)
            self.assertIn("拍摄账号", tab.view.show_warning.call_args.args[0])
        self.bar.photographer.setCurrentIndex(self.bar.photographer.findData(7))
        self.tab._on_workflow_start_requested()
        self.assertTrue(self.tab.spike_panel.workflow.active)
        self.assertFalse(self.bar.source.isEnabled())
        self.assertFalse(self.bar.photographer.isEnabled())
        self.assertEqual(self.tab._save_dir.name, "群体甲_麦穗_张三")
        self.assertEqual(self.tab.spike_panel.workflow.prefix, "RIL8_行001")
        self.assertEqual(self.tab._report_context["owner"], 7)
        self.assertEqual(self.grain._offline_photographer_id, 7)
        self.tab._request_field_tag_api.assert_not_called()
        self.service.sync_once()
        self.service._transport.assert_not_called()
        self.reset(self.tab)
        self.assertTrue(self.bar.source.isEnabled())
        self.bar.source.setCurrentIndex(0)
        self.assertFalse(self.service.offline)
        self.assertFalse(self.grain.le_bearer_key.isHidden())
        self.tab._on_workflow_start_requested()
        self.assertIn("Bearer", self.tab.view.show_warning.call_args.args[0])
        self.tab.le_bearer_key.setText("online")
        self.tab._on_workflow_start_requested()
        self.tab._request_field_tag_api.assert_called_once()
        self.assertFalse(self.bar.source.isEnabled())

    def test_missing_ambiguous_and_unreadable_never_fall_back_to_old_or_online(self):
        self.db.rename(self.root / "outside.db")
        self.bar.source.setCurrentIndex(1)
        self.assertIn("未发现", self.tab.lbl_planting_info.text())
        self.bar.source.setCurrentIndex(0)
        (self.root / "outside.db").rename(self.db)
        broken = self.root / "field-tags-broken.sqlite3"
        broken.write_bytes(b"broken")
        self.bar.source.setCurrentIndex(1)
        self.assertIn("多个", self.tab.lbl_planting_info.text())
        with patch("ui.tag_source_bar.QFileDialog.getOpenFileName", return_value=(str(self.db), "")):
            self.bar.browse.click()
        self.assertIsNotNone(self.tab._tag_db)
        self.bar.photographer.setCurrentIndex(1)
        self.bar.load_file(broken)
        self.assertIsNone(self.tab._tag_db)
        self.assertIsNone(self.bar.photographer.currentData())
        self.tab.le_prefix.setText("P1")
        self.tab._on_workflow_start_requested()
        self.assertTrue(self.service.offline)
        self.assertFalse(self.tab.spike_panel.workflow.active)
        self.tab._request_field_tag_api.assert_not_called()

    def test_unknown_ck_and_external_in_wrong_tab_block_without_retaining_identity(self):
        self.offline()
        for code, reason in (("P123", "未找到"), ("P2", "CK"), ("P3", "籽粒")):
            self.tab.le_prefix.setText(code)
            self.tab._on_workflow_start_requested()
            self.assertIn(reason, self.tab.view.show_warning.call_args.args[0])
            self.assertFalse(self.tab._qr_request_pending)
            self.assertIsNone(self.tab._report_context)
            self.assertIsNone(self.tab._qr_info)
            self.assertTrue(self.bar.source.isEnabled())
        self.tab._request_field_tag_api.assert_not_called()
        self.grain.le_prefix.setText("P3")
        self.grain._on_workflow_start_requested()
        self.assertEqual(self.grain._save_dir.name, "测试外部批次_籽粒_张三")
        self.assertEqual(self.grain.spike_panel.workflow.prefix, "外01_行01-A01")
        self.assertEqual(self.grain._report_context["owner"], 7)
        self.assertFalse(self.bar.isEnabled())

    def test_real_qr_png_metadata_queue_and_same_id_resume(self):
        self.offline()
        tab = self.tab
        tab.btn_prefix_qr.click()
        qr = cv2.QRCodeEncoder_create().encode("P1")
        image = cv2.resize(qr, (500, 500), interpolation=cv2.INTER_NEAREST)
        tab._latest_preview_bgr = cv2.cvtColor(np.pad(image, 120, constant_values=255), cv2.COLOR_GRAY2BGR)
        tab._on_workflow_start_requested()
        self.assertTrue(pump(lambda: not tab._qr_request_pending))
        self.assertTrue(tab.spike_panel.workflow.active, tab.view.show_warning.call_args)
        self.assertEqual(tab._active_field_tag_code, "P1")
        tab.camera.is_connected = lambda: True
        tab.camera.device = None
        tab._get_current_frame_snapshot_for_snap = lambda: FrameSnapshot(
            np.zeros((8, 12, 3), np.uint8), sample_frame()
        )
        folder = tab._save_dir
        tab.snap()
        tab._err.assert_not_called()
        self.assertTrue(pump(lambda: self.window.pipeline.pending_count == 0))
        path = folder / "RIL8_行001_Rep1_front.png"
        _, types, blocks = cv2.imdecodeWithMetadata(np.fromfile(str(path), np.uint8))
        block = blocks[list(types).index(cv2.IMAGE_METADATA_XMP)]
        xmp = xmp_json(bytes(block).rstrip(b"\x00"))
        self.assertEqual(xmp["sample"]["prefix_source"], "qr")
        self.assertEqual(xmp["planting"]["photographer"], {"id": 7, "display_name": "张三"})
        self.assertEqual(xmp["planting"]["offline_exported_at"], "2026-12-25T09:10:00+08:00")
        ((capture_id, payload, actor, owner),) = self.service.outbox.pending()
        self.assertEqual(capture_id, xmp["capture_id"])
        self.assertEqual(json.loads(payload)["offline_photographer_id"], 7)
        self.assertEqual((actor, owner), ("key:offline:7", 7))
        self.service.sync_once()
        self.service._transport.assert_not_called()
        tab._request_field_tag_api.assert_not_called()
        self.reset(tab)
        tab.btn_prefix_manual.click()
        tab.le_prefix.setText("P1")
        tab._on_workflow_start_requested()
        self.assertEqual(tab.spike_panel.workflow.current_step().side, "side")
        self.assertEqual(folder, tab._save_dir)
        self.reset(tab)
        self.bar.photographer.setCurrentIndex(self.bar.photographer.findData(1))
        tab._on_workflow_start_requested()
        self.assertNotEqual(folder, tab._save_dir)
        self.assertEqual(tab.spike_panel.workflow.current_step().side, "front")
