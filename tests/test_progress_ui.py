import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch, Mock
from qr_frames import card, feed
from test_capture_ui import pump

from core.progress_sync import Outbox, SyncService
from capture_fixtures import tag_payload, tag_info
from test_qr_ui import QT_AVAILABLE, QApplication, CaptureWidget, _FakeReply, _FakeScorer


@unittest.skipUnless(QT_AVAILABLE, '没有 Qt')
class ProgressUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = SyncService(self.root/'queue', start=False)
        with patch('ui.capture_widget.BRISQUEScorer', return_value=_FakeScorer()):
            self.widget = CaptureWidget('wheat', reporter=self.service)
        self.widget._save_root = self.root/'photos'
        self.widget._save_root.mkdir()
        self.widget._save_dir = self.widget._save_root
        self.widget.le_bearer_key.setText('secret-a')
        self.widget._append_capture_log = Mock()
        self.widget.show()
        self.app.processEvents()

    def tearDown(self):
        pump(lambda: not self.widget._pending())
        self.widget._stream = None
        self.widget.shutdown()
        self.widget.close()
        self.service.close()
        self.app.processEvents()
        self.tmp.cleanup()

    def qr(self, group_id, name, material, *, entry=1, source='qr', ck=False):
        self.widget._set_prefix_source(source)
        payload = tag_payload(entry=entry, population_id=group_id, group=name, number=material, ck=ck)
        reply = _FakeReply(200, json.dumps(payload, ensure_ascii=False).encode())
        with patch.object(self.widget, "_request_field_tag_api") as api:
            if source == "qr":
                feed(self.widget, card(f"P{entry}"))
            else:
                self.widget.le_prefix.setText(f"P{entry}")
                self.widget.spike_panel.btn_start.click()
            api.assert_called_once_with(self.widget._qr_request_id, f"P{entry}")
        self.widget._on_field_tag_reply_finished(self.widget._qr_request_id, reply)
        if not ck:
            self.assertTrue(pump(lambda: self.widget.spike_panel.workflow.active))

    def take(self):
        self.widget.snap()
        self.assertTrue(pump(lambda: not self.widget._pending()))
        self.assertGreater(self.widget.spike_panel.workflow.saved_count, 0)

    def reset(self):
        self.widget.spike_panel.workflow.reset()
        self.widget._on_workflow_state_changed(False)

    def test_jpg_resume_does_not_change_png_default_for_next_row(self):
        tab = self.widget
        self.assertEqual(tab.cb_format.currentText(), "PNG")
        tab.cb_format.setCurrentText("JPG")
        self.qr(1, "群体甲", "A")
        self.take()
        self.assertEqual(len(list(tab._save_dir.glob("*.jpg"))), 1)
        self.reset()
        tab.cb_format.setCurrentText("PNG")
        self.qr(1, "群体甲", "A")
        self.assertEqual(tab.cb_format.currentText(), "JPG")
        self.assertEqual(tab.spike_panel.workflow.saved_count, 1)
        self.reset()
        self.assertEqual(tab.cb_format.currentText(), "PNG")
        self.qr(1, "群体甲", "B", entry=2)
        self.take()
        self.assertEqual(len(list(tab._save_dir.glob("*.png"))), 1)
        self.assertEqual(len(list(tab._save_dir.glob("*.jpg"))), 1)

    def test_group_switch_and_same_material_other_row_starts_fresh(self):
        self.qr(1, '群体甲', 'RIL8')
        first = self.widget._save_dir
        self.assertEqual(first.name, '群体甲_麦穗_张三')
        self.assertTrue(self.widget.spike_panel.workflow.active)
        self.take()
        self.assertFalse(self.widget.le_bearer_key.isEnabled())
        self.widget._refresh_capture_capacity()
        self.assertFalse(self.widget.btn_choose_dir.isEnabled())
        self.assertTrue((first/'RIL8_行1_Rep1_front.png').exists())
        self.reset()
        self.qr(1, '群体甲', 'RIL8', entry=2)
        self.assertEqual(first, self.widget._save_dir)
        self.assertEqual(self.widget.spike_panel.workflow.current_step().side, 'front')
        self.assertEqual(self.widget.spike_panel.workflow.prefix, 'RIL8_行2')
        self.reset()
        self.qr(2, '群体乙', 'RIL8', entry=3)
        self.assertNotEqual(first, self.widget._save_dir)
        self.reset()
        self.qr(1, '群体甲', 'RIL8')
        self.assertEqual(self.widget.spike_panel.workflow.current_step().side, 'side')
        self.assertEqual(self.widget._active_field_tag_code, 'P1')

    def test_manual_tag_uses_same_identity_and_ck_never_starts(self):
        self.qr(None, '无群体', 'CS', source='manual')
        self.assertTrue(self.widget.spike_panel.workflow.active)
        self.assertEqual(self.widget._save_dir.name, '无群体_麦穗_张三')
        self.assertEqual(self.widget._report_context['planting_entry_id'], 1)
        self.assertIsNone(self.widget._report_context['membership_id'])
        self.assertEqual(self.widget.spike_panel.workflow.prefix, 'CS_行1')
        self.reset()
        self.qr(1, '群体甲', 'CK', entry=2, ck=True)
        self.assertFalse(self.widget.spike_panel.workflow.active)
        self.assertIsNone(self.widget._active_field_tag_code)
        self.assertIsNone(self.widget._report_context)

    def test_direct_capture_and_unresolved_start_cannot_bypass_tag_lookup(self):
        self.widget.camera.is_connected = lambda: True
        with patch.object(self.widget, '_err') as error:
            self.widget.le_prefix.setText('RIL8')
            self.widget.snap()
            error.assert_called_once()
        with patch('ui.spike_panel.QMessageBox.warning'):
            self.assertFalse(self.widget.spike_panel.start_with_prefix('RIL8'))
        self.assertIsNone(self.widget._report_context)

    def test_required_positions_cannot_be_shortened_and_complete_row_can_retake(self):
        panel = self.widget.spike_panel
        panel.sp_total.setValue(1)
        panel.sp_start_rep.setValue(4)
        self.qr(1, '群体甲', 'RIL8')
        self.assertEqual(panel.workflow.total, 5)
        self.assertEqual(len(panel.workflow.steps()), 10)
        self.assertEqual(panel.workflow.current_step().rep, 1)
        self.assertFalse(panel.sp_total.isEnabled())
        self.take()
        folder = self.widget._save_dir
        for rep in range(1, 6):
            for side in ('front', 'side'):
                (folder / f'RIL8_行1_Rep{rep}_{side}.png').touch()
        self.reset()
        with patch('ui.spike_panel.QMessageBox.question') as question:
            self.qr(1, '群体甲', 'RIL8')
            question.assert_not_called()
        self.assertTrue(panel.workflow.active)
        self.assertTrue(panel.workflow.is_complete())
        self.assertIsNone(panel.workflow.current_step())
        self.assertFalse(self.widget.btn_snap.isEnabled())
        self.assertEqual(self.widget.banner.action.text(), "选择重拍位置")

    def test_retry_registers_key_without_new_capture(self):
        self.widget._retry_progress_sync()
        self.assertIn('secret-a', self.service.keys.values())

    def test_other_tab_key_change_cancels_pending_qr_and_defers_during_capture(self):
        self.widget._set_prefix_source('qr')
        self.widget._qr_request_id = 12
        self.widget._set_qr_request_pending(True)
        self.widget.set_bearer_key('secret-b')
        self.assertFalse(self.widget._qr_request_pending)
        self.assertNotEqual(self.widget._qr_request_id, 12)
        self.widget.set_bearer_key('secret-a')
        self.qr(1, '群体甲', 'A1')
        self.take()
        original_context = dict(self.widget._report_context)
        self.widget.set_bearer_key('secret-b')
        self.assertEqual(self.widget.le_bearer_key.text(), 'secret-a')
        self.assertEqual(self.widget._report_context, original_context)
        self.reset()
        self.assertEqual(self.widget.le_bearer_key.text(), 'secret-b')

    def test_last_photo_queue_failure_during_close_survives_offline_retry(self):
        from test_capture_pipeline import job
        from ui.main_window import MainWindow

        with patch('ui.capture_widget.BRISQUEScorer', return_value=_FakeScorer()):
            window = MainWindow(reporter=self.service)
        self.service.set_offline(True)
        context = dict(self.service.offline_snapshot(1), year=2026, location='测试地点')
        capture = replace(job(self.root, 1), reporting=context)

        def finish_last_save(pipeline):
            # 关窗读取任务数时，模拟最后一张主图已保存、统计入队失败，保存任务随之结束。
            pipeline.primary_saved(capture)
            return 0

        try:
            window.show()
            with (patch.object(self.service.outbox, 'enqueue', side_effect=sqlite3.OperationalError('disk full')),
                  patch.object(type(window.pipeline), 'pending_count', property(finish_last_save))):
                self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn(capture.id, self.service.failed_local)
            self.assertFalse(self.service.outbox.pending())

            # 离线恢复写盘后即可关闭，重开队列仍保留这张照片的唯一待传记录。
            self.assertTrue(self.service.sync_once())
            self.assertFalse(self.service.failed_local)
            self.assertTrue(window.close())
            rows = Outbox(self.service.outbox.path).pending()
            self.assertEqual([row[0] for row in rows], [capture.id])
        finally:
            self.service.failed_local.clear()
            window.close()
            window.deleteLater()

    def test_disk_failure_blocks_start_and_close_without_losing_unsaved_queue(self):
        from ui.main_window import MainWindow
        self.widget._qr_info = tag_info()
        self.widget._active_field_tag_code = 'P1'
        with patch.object(self.service.outbox, 'set', side_effect=sqlite3.OperationalError('disk full')):
            ok, message = self.widget._spike_precheck()
        self.assertFalse(ok)
        self.assertIn('统计队列', message)
        with patch('ui.capture_widget.BRISQUEScorer', return_value=_FakeScorer()):
            window = MainWindow(reporter=self.service)
        try:
            window.show()
            self.service.failed_local['test'] = ('retained',)
            with patch.object(self.service, 'retry', side_effect=sqlite3.OperationalError('disk full')):
                self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn('test', self.service.failed_local)
        finally:
            self.service.failed_local.clear()
            window.close()
