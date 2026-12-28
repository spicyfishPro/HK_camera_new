"""连续预览、独立快门、异步写盘及登记身份的端到端测试。不接真实设备或服务器。"""
from __future__ import annotations

import json
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_qr_ui import QApplication, CaptureWidget, _FakeScorer
from test_capture_ui import pump
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtTest import QTest

from capture_fixtures import tag_payload, write_tag_database
from core.acquisition_metadata import save_bgr_atomic
from core.offline_tags import OfflineTagDatabase
from core.progress_sync import SyncService
from device_fixtures import LabDevice
from qr_frames import SimulatedStream, card, feed


class ContinuousCapture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lab = LabDevice()
        self.db_path = self.root / "field-tags.sqlite3"
        self.rows = {
            "P1": tag_payload(entry=1, number="A", row="001"),
            "P2": tag_payload(entry=2, number="B", row="002"),
            "P3": tag_payload(entry=3, number="C", row="003"),
            "P4": tag_payload(entry=4, ck=True),
            "P5": dict(tag_payload(entry=5), source_reference={"kind": "external"}, section=None),
            "P6": tag_payload(entry=6),
        }
        self.rows["P6"]["membership"]["is_active"] = False
        self.person = {"id": 1, "display_name": "张三"}
        self.lab.handler = lambda action, data: (200, self.rows[data["code"]])
        self.db = OfflineTagDatabase.open(write_tag_database(self.db_path, *self.rows.values()))
        self.service = SyncService(self.root / "queue", start=False, device=self.lab.client, transport=Mock())
        self.gate = threading.Event()
        self.t = None

    def open(self, mode="grain", online=False):
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()):
            self.t = t = CaptureWidget(mode, reporter=self.service)
        t._err = Mock()
        t.view.show_warning = Mock()
        t._append_capture_log = Mock()
        t._save_root = t._save_dir = self.root / "photos"
        t.resize(1090, 690)
        t.show()
        t.activateWindow()
        self.app.processEvents()
        t.set_registration(self.person)
        t.set_tag_source(not online, self.db if not online else None, None)
        t.btn_prefix_qr.click()
        t.view.setFocus()
        self.stream = SimulatedStream(t, card("P1"))
        self.scanner = t.auto.scanner
        self.wf = t.spike_panel.workflow
        self.events = []
        t._pipeline_event.connect(self.events.append)
        return t

    def tearDown(self):
        self.gate.set()
        t = self.t
        if t:
            t.pipeline._saver = save_bgr_atomic
            for event in self.events:
                if event.state == "failed":
                    t.pipeline.retry(event.id)
            pump(lambda: not t._pending())
            t._stream = None
            t.shutdown()
            t.close()
            t.deleteLater()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.service.close()
        self.app.processEvents()
        self.tmp.cleanup()

    def see(self, *codes, state="ready", times=3):
        t = self.t
        feed(t, card(*codes), times)
        self.assertTrue(pump(lambda: t.banner.kind == state), (t.banner.title.text(), t.banner.detail.text()))

    def wait_for_terminal(self):
        # Qt 分别向界面和测试观察者投递跨线程信号。等待同一张的两个槽都执行。
        self.assertTrue(pump(lambda: not self.t._pending() and self.stream.shutters
                             and self.events and self.events[-1].id == self.stream.shutters[-1]
                             and self.events[-1].state in ("saved", "capture_failed")))

    def shoot(self, mark=12, code=None):
        t = self.t
        code = code or t._active_field_tag_code
        feed(t, card(code, mark=mark), count=1)
        self.assertTrue(t.btn_snap.isEnabled(), t.banner.detail.text())
        n = len(self.stream.shutters)
        t.btn_snap.click()
        self.wait_for_terminal()
        self.assertEqual(len(self.stream.shutters), n + 1)
        self.assertEqual(self.events[-1].state, "saved", self.events[-1].message)
        t._err.assert_not_called()

    def select(self, *keys):
        t = self.t
        counts = []

        def choose():
            dialog = self.app.activeModalWidget()
            if not dialog:
                return
            counts.append((len(dialog.positions()), dialog.confirm.isEnabled()))
            for key in keys:
                dialog.boxes[key].click()
            QTest.keyClick(dialog.confirm, Qt.Key.Key_Space)
            counts.append((len(dialog.positions()), dialog.isVisible()))
            if keys:
                dialog.confirm.click()
            else:
                dialog.reject()

        QTimer.singleShot(10, choose)
        t.banner.action.click()
        self.assertEqual(counts, [(0, False), (len(keys), True)])

    def test_preview_is_read_only_fifo_no_auto_shutter_and_completion(self):
        t = self.open(online=True)
        self.assertTrue(t.spike_panel.btn_start.isHidden())
        self.assertTrue(t.spike_panel.btn_reset.isEnabled())
        feed(t, card("P1"), 2)
        self.assertEqual(t.banner.kind, "reading")
        self.assertEqual(self.lab.actions, [])
        QTest.keyClick(t, Qt.Key.Key_Space)
        self.see("P1", times=8)
        self.assertIn("第 001 行", t.banner.title.text())
        self.assertFalse(t._save_root.exists())
        self.assertEqual(self.lab.actions, ["tag"])
        self.assertFalse(self.stream.shutters)
        self.see("P2")
        self.assertEqual(t._active_field_tag_code, "P2")
        self.assertFalse(t._save_root.exists())
        for n in range(3):
            self.shoot(n)
        self.assertTrue(self.wf.is_complete())
        self.assertEqual(t.banner.kind, "complete")
        self.assertIn("3/3", t.banner.title.text())
        with patch("ui.spike_panel.QMessageBox.question") as dialog:
            self.see("P2", state="complete", times=9)
            QTest.keyClick(t, Qt.Key.Key_Space)
            t.snap()
            dialog.assert_not_called()
        self.assertEqual(len(self.stream.shutters), 3)
        self.assertEqual(self.lab.actions, ["tag", "tag"])
        self.assertFalse(t.spike_panel._reset_timer.isActive())
        self.see("P1")
        self.assertEqual(self.wf.current_step().rep, 1)
        self.shoot()
        self.assertEqual(self.wf.current_step().rep, 2)
        self.assertEqual(len(self.service.outbox.pending()), 4)
        self.assertEqual(len(list(t._save_root.rglob("*.png"))), 4)

    def test_both_choices_and_resume_with_missing_positions(self):
        t = self.open("wheat")
        self.see("P1")
        self.shoot()
        self.assertTrue(t.spike_panel.locked)
        self.see("P2", state="error")
        self.assertTrue(pump(lambda: t.auto._operation == "switch"))
        self.assertIn("是否提前结束 A 并切换到 B", t.banner.title.text())
        self.assertIn("1/10", t.banner.detail.text())
        self.assertIn("Rep1 侧面", t.banner.detail.text())
        self.assertIn("第 002 行", t.banner.detail.text())
        t.banner.cancel.click()
        self.see("P2", state="error", times=6)
        self.assertEqual(t.auto._operation, "review")
        self.assertFalse(t.btn_snap.isEnabled())
        t.snap()
        self.assertEqual(len(self.stream.shutters), 1)
        self.see("P1", state="locked")
        self.assertEqual(self.wf.current_step().side, "side")
        self.shoot()
        self.see("P2", state="error")
        self.assertTrue(pump(lambda: t.auto._operation == "switch"))
        t.banner.action.click()
        self.assertFalse(t.btn_snap.isEnabled())
        feed(t, card("P2"), 2)
        self.assertFalse(t.btn_snap.isEnabled())
        self.see("P2", times=1)
        self.assertEqual(t._active_field_tag_code, "P2")
        self.assertEqual(self.wf.saved_count, 0)
        self.see("P1")
        self.assertEqual(self.wf.saved_count, 2)
        self.assertEqual((self.wf.current_step().rep, self.wf.current_step().side), (2, "front"))
        self.assertEqual(len(self.service.outbox.pending()), 2)
        self.assertFalse(self.lab.actions)

    def test_complete_grain_explicit_multiple_positions_failed_score_and_retry(self):
        t = self.open()
        self.see("P1")
        for i in range(3):
            self.shoot(i)
        old = {p.name: p.read_bytes() for p in t._save_dir.glob("*.png")}
        self.select()
        self.assertTrue(self.wf.is_complete())
        self.select((3, ""), (1, ""))
        self.assertEqual(self.wf.current_step().rep, 1)
        self.assertTrue(self.wf.retaking)
        self.assertEqual(self.wf.saved_count, 3)
        with patch.object(t.brisque, "score_prepared", return_value=999):
            t.snap()
            self.wait_for_terminal()
        self.assertEqual(self.events[-1].state, "capture_failed")
        self.assertEqual(len(self.service.outbox.pending()), 3)
        self.assertEqual(old, {p.name: p.read_bytes() for p in t._save_dir.glob("*.png")})
        self.see("P1", state="locked")
        t.pipeline._saver = Mock(side_effect=OSError("test disk error"))
        t.snap()
        self.assertTrue(pump(lambda: t.pipeline.has_failures and self.events[-1].state == "failed"))
        self.assertFalse(t.btn_snap.isEnabled())
        self.assertEqual(old, {p.name: p.read_bytes() for p in t._save_dir.glob("*.png")})
        self.assertEqual(len(self.service.outbox.pending()), 3)
        t.pipeline._saver = save_bgr_atomic
        t.gallery.retry.click()
        self.wait_for_terminal()
        self.assertEqual(self.wf.current_step().rep, 3)
        self.shoot(220)
        self.assertTrue(self.wf.is_complete())
        self.assertEqual(self.wf.saved_count, 3)
        self.assertEqual(len(list(t._save_dir.glob("*.png"))), 3)
        changed = {p.name for p in t._save_dir.glob("*.png") if p.read_bytes() != old[p.name]}
        self.assertEqual(changed, {"A_行001_Rep1.png", "A_行001_Rep3.png"})
        records = [json.loads(row[1]) for row in self.service.outbox.pending()]
        self.assertEqual(len(records), 5)
        self.assertEqual(len({(r["planting_entry_id"], r["rep"], r["side"]) for r in records}), 3)

    def test_completed_wheat_return_and_retake_only_selected_views(self):
        t = self.open("wheat")
        self.see("P1")
        for i in range(10):
            self.shoot(i)
        old = {p.name: p.read_bytes() for p in t._save_dir.glob("*.png")}
        self.see("P2")
        self.see("P1", state="complete")
        self.assertIsNone(self.wf.current_step())
        self.assertFalse(t.btn_snap.isEnabled())
        self.select((2, "side"), (5, "front"))
        self.assertEqual(self.wf.current_step().label, "R2·侧")
        self.shoot(110)
        self.assertEqual(self.wf.current_step().label, "R5·正")
        self.shoot(120)
        self.assertEqual(self.wf.saved_count, 10)
        self.assertTrue(self.wf.is_complete())
        changed = {p.name for p in t._save_dir.glob("*.png") if p.read_bytes() != old[p.name]}
        self.assertEqual(changed, {"A_行001_Rep2_side.png", "A_行001_Rep5_front.png"})
        self.assertEqual(len(list(t._save_dir.glob("*.png"))), 10)

    def test_changed_empty_invalid_and_two_codes_at_exact_shutter_do_not_advance(self):
        t = self.open()
        self.see("P1")
        for codes in (("P2",), (), ("BAD",), ("P1", "P2"), ("P1", "P1")):
            with self.subTest(codes=codes):
                self.stream.before_shutter = lambda: setattr(self.stream, "frame", card(*codes))
                t.snap()
                self.wait_for_terminal()
                self.assertEqual(self.events[-1].state, "capture_failed")
                self.assertEqual(self.wf.current_step().rep, 1)
                self.assertFalse(self.wf.current_step().overwrite_allowed)
                self.assertFalse(t.btn_snap.isEnabled())
                self.assertFalse(t._save_root.exists())
                self.assertEqual(self.service.outbox.pending(), [])
                self.see("P1")
        self.stream.before_shutter = None
        self.shoot()
        self.assertEqual(self.wf.saved_count, 1)

    def test_preview_ambiguity_inactive_ck_type_lookup_error_reset(self):
        t = self.open("wheat")
        self.see("P1")
        for codes in ((), ("P1", "P2"), ("BAD",), ("P4",), ("P5",), ("P6",), ("P999",)):
            with self.subTest(codes=codes):
                self.see(*codes, state="error")
                self.assertFalse(t.btn_snap.isEnabled())
                t.snap()
                self.assertFalse(self.stream.shutters)
                self.assertFalse(t._save_root.exists())
        self.assertFalse(self.lab.actions)
        self.see("P3")
        self.assertEqual(t._active_field_tag_code, "P3")
        t.spike_panel.btn_reset.click()
        self.assertIsNone(t._qr_info)
        self.assertFalse(t.auto.allowed())
        self.assertFalse(self.wf.active)

    def test_busy_writer_blocks_switch_until_terminal_and_final_auto_transition(self):
        t = self.open()
        self.see("P1")
        original_saver = t.pipeline._saver

        def slow(*args, **kwargs):
            self.gate.wait(5)
            return original_saver(*args, **kwargs)

        t.pipeline._saver = slow
        t.snap()
        self.assertTrue(pump(lambda: not t._snap_in_flight))
        self.see("P2", state="locked")
        self.assertTrue(pump(lambda: t.auto._conflict()))
        self.assertTrue(t.banner.action.isHidden())
        self.assertFalse(t.spike_panel.btn_reset.isEnabled())
        self.assertEqual(self.wf.saved_count, 0)
        self.gate.set()
        self.assertTrue(pump(lambda: t.auto._operation == "switch"))
        self.assertIn("1/3", t.banner.detail.text())
        self.see("P1", state="locked")
        self.shoot()
        self.gate.clear()
        t.snap()
        self.assertTrue(pump(lambda: not t._snap_in_flight))
        self.see("P2", state="locked")
        self.assertTrue(pump(lambda: t.auto._conflict()))
        self.assertEqual(self.wf.saved_count, 2)
        self.gate.set()
        self.assertTrue(pump(lambda: t.banner.kind == "ready" and t._active_field_tag_code == "P2"))
        self.assertEqual(len(self.stream.shutters), 3)
        self.assertEqual(self.wf.saved_count, 0)
        self.assertEqual(len(self.service.outbox.pending()), 3)

    def test_new_card_does_not_wait_for_stuck_previous_lookup(self):
        t = self.open(online=True)
        entered = threading.Event()

        def respond(action, data):
            if data["code"] == "P1":
                entered.set()
                self.gate.wait(8)
            return 200, self.rows[data["code"]]

        self.lab.handler = respond
        feed(t, card("P1"))
        self.assertTrue(pump(entered.is_set))
        first = t._lookup_futures[0]
        self.see("P2")
        self.assertFalse(first.done())
        self.gate.set()
        self.assertTrue(pump(first.done))
        self.app.processEvents()
        self.assertEqual(t._active_field_tag_code, "P2")
        self.assertEqual(self.lab.actions, ["tag", "tag"])
        self.assertFalse(self.stream.shutters)

    def test_slow_tag_one_fresh_signed_retry_and_late_failure(self):
        t = self.open(online=True)
        entered = threading.Event()
        requests = []
        def respond(action, body):
            requests.append(json.loads(body)["data"])
            if len(requests) == 1:
                entered.set()
                self.gate.wait(8)
                raise TimeoutError()
            return self.lab.transport(action, body)

        self.lab.client._transport = respond
        feed(t, card("P1"))
        self.assertTrue(pump(entered.is_set))
        first = t._lookup_futures[0]
        self.assertTrue(t._tag_retry_timer.isActive())
        t._tag_retry_timer.timeout.emit()
        t._tag_retry_timer.timeout.emit()
        self.assertTrue(pump(lambda: t.banner.kind == "ready"))
        self.gate.set()
        self.assertTrue(pump(first.done))
        self.app.processEvents()
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["payload"], requests[1]["payload"])
        self.assertNotEqual(requests[0]["nonce"], requests[1]["nonce"])
        self.assertEqual(t._active_field_tag_code, "P1")
        self.assertFalse(t._qr_timeout_timer.isActive())
        self.assertFalse(t.auto.error)
        self.assertFalse(self.stream.shutters)

    def test_transport_retries_once_but_rate_limit_does_not_retry(self):
        t = self.open(online=True)
        def respond(action, data):
            if data["code"] == "P1":
                raise ConnectionResetError()
            return 429, {"error": "throttled"}

        self.lab.handler = respond
        self.see("P1", state="error", times=7)
        self.assertEqual(self.lab.actions, ["tag"] * 2)
        self.assertFalse(t._tag_retry_timer.isActive())
        self.see("P2", state="error", times=7)
        self.assertEqual(self.lab.actions, ["tag"] * 3)
        self.assertIn("频繁", t.auto.error)
        self.assertFalse(t._tag_retry_timer.isActive())
        self.assertFalse(self.stream.shutters)

    def test_network_recovers_while_same_card_stays_in_view_without_pressing_retry(self):
        t = self.open(online=True)
        requests = []

        def respond(action, body):
            requests.append(json.loads(body)["data"])
            if len(requests) <= 2:
                raise socket.gaierror()
            if len(requests) == 3:
                return 503, {}
            return self.lab.transport(action, body)

        self.lab.client._transport = respond
        self.see("P1", state="error", times=6)
        self.assertEqual(len(requests), 2)
        self.assertIn("2 秒后自动重试", t.banner.detail.text())
        self.assertFalse(t.btn_snap.isEnabled())
        feed(t, card("P1"), 4)
        self.assertEqual(len(requests), 2)
        t.auto._retry_at = time.perf_counter() - 1
        t.auto.tick()
        self.assertEqual(len(requests), 2)  # 没有新预览帧不能重试
        self.see("P1", state="error", times=3)
        self.assertEqual(len(requests), 3)
        self.assertIn("5 秒后自动重试", t.banner.detail.text())
        t.auto._retry_at = time.perf_counter() - 1
        self.see("P1")
        self.assertEqual(len(requests), 4)
        self.assertEqual(len({req["nonce"] for req in requests}), 4)
        self.assertFalse(t.auto.retrying)
        self.assertFalse(self.stream.shutters)
        self.assertEqual(t._active_field_tag_code, "P1")
        self.shoot()

    def test_timeout_retries_fresh_request_and_discards_late_old_response(self):
        t = self.open(online=True)
        entered = threading.Event()
        both = threading.Event()

        def respond(action, data):
            if not both.is_set():
                if entered.is_set():
                    both.set()
                entered.set()
                self.gate.wait(10)
                return 404, {"error": "not_found"}
            return 200, self.rows[data["code"]]

        self.lab.handler = respond
        feed(t, card("P1"))
        self.assertTrue(pump(entered.is_set))
        t._tag_retry_timer.timeout.emit()
        self.assertTrue(pump(both.is_set))
        first, second = t._lookup_futures
        before = t._qr_request_id
        t._on_field_tag_request_timeout()
        self.assertTrue(t.auto.retrying)
        self.assertFalse(t._qr_request_pending)
        self.assertFalse(t._tag_retry_timer.isActive())
        t.auto._retry_at = time.perf_counter() - 1
        self.see("P1")
        self.assertGreater(t._qr_request_id, before)
        self.assertFalse(first.done() or second.done())
        self.gate.set()
        self.assertTrue(pump(lambda: first.done() and second.done()))
        self.app.processEvents()
        self.assertEqual(t._active_field_tag_code, "P1")
        self.assertFalse(t.auto.error)
        self.assertEqual(self.lab.actions, ["tag", "tag", "tag"])
        self.assertFalse(self.stream.shutters)

    def test_service_outage_bounds_attempts_and_manual_retry_is_still_available(self):
        t = self.open(online=True)
        self.lab.handler = lambda *_: (502, {})
        self.see("P1", state="error")
        for n, delay in enumerate((2, 5, 10), 1):
            self.assertEqual(len(self.lab.actions), n)
            self.assertIn(f"{delay} 秒后自动重试", t.auto.error)
            self.assertFalse(t._tag_retry_timer.isActive())
            t.auto._retry_at = time.perf_counter() - 1
            self.see("P1", state="error", times=4)
        self.assertIn("自动重试已结束", t.auto.error)
        self.assertFalse(t.auto.retrying)
        feed(t, card("P1"), 6)
        self.assertEqual(len(self.lab.actions), 4)
        self.lab.handler = lambda _, data: (200, self.rows[data["code"]])
        t.banner.action.click()
        self.see("P1")
        self.assertEqual(len(self.lab.actions), 5)
        self.assertFalse(self.stream.shutters)

    def test_backoff_cancelled_by_card_change_no_tag_or_manual_mode(self):
        t = self.open(online=True)
        seen = []

        def respond(_, data):
            seen.append(data["code"])
            if data["code"] == "P1":
                return 504, {}
            return 200, self.rows[data["code"]]

        self.lab.handler = respond
        self.see("P1", state="error")
        self.assertTrue(t.auto.retrying)
        t.auto._retry_at = time.perf_counter() - 1
        self.see("P2")
        self.assertFalse(t.auto.retrying)
        self.assertEqual(seen, ["P1", "P2"])
        self.see("P1", state="error")
        feed(t, card(), count=1)
        self.assertFalse(t.auto.retrying)
        self.see("P1", state="error")
        self.assertTrue(t.auto.retrying)
        t.btn_prefix_custom.click()
        self.assertFalse(t.auto.retrying)
        self.assertEqual(seen, ["P1", "P2", "P1", "P1"])
        self.assertFalse(self.stream.shutters)

    def test_non_transient_failures_and_manual_lookup_do_not_auto_retry(self):
        t = self.open(online=True)
        for status, error in [(401, "unauthorized"), (404, "not_found"), (429, "throttled"),
                              (403, "person_changed"), (200, "malformed")]:
            self.lab.handler = lambda *_: (status, {"error": error})
            t.auto.invalidate()
            self.see("P1", state="error", times=4)
            self.assertFalse(t.auto.retrying)
        self.assertEqual(len(self.lab.actions), 5)
        self.lab.handler = Mock(side_effect=ssl.SSLCertVerificationError())
        t.auto.invalidate()
        self.see("P1", state="error", times=4)
        self.assertFalse(t.auto.retrying)
        t.btn_prefix_manual.click()
        self.lab.handler = Mock(side_effect=ConnectionResetError())
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        self.assertTrue(pump(lambda: not t._qr_request_pending))
        self.assertFalse(t.auto.retrying)
        self.assertFalse(t._tag_retry_timer.isActive())
        self.lab.handler.assert_called_once()
        self.assertFalse(self.wf.active)
        self.assertFalse(self.stream.shutters)

    def test_stale_lookup_on_new_card_no_request_loop_and_timeout(self):
        t = self.open(online=True)
        entered = threading.Event()

        def respond(action, data):
            if data["code"] == "P1":
                entered.set()
                self.gate.wait(5)
            if data["code"] == "P3":
                return 503, {}
            return 200, self.rows[data["code"]]

        self.lab.handler = respond
        feed(t, card("P1"))
        self.assertTrue(pump(entered.is_set))
        first = t._qr_request_id
        feed(t, card("P2"), 4)
        self.assertNotEqual(first, t._qr_request_id)
        self.assertNotEqual(t._active_field_tag_code, "P1")
        self.gate.set()
        self.assertTrue(pump(lambda: t.banner.kind == "ready"))
        self.assertEqual(t._active_field_tag_code, "P2")
        self.assertEqual(self.lab.actions, ["tag", "tag"])
        self.see("P3", state="error", times=9)
        self.assertEqual(self.lab.actions, ["tag"] * 3)
        self.assertFalse(t.auto.allowed())
        self.gate.clear()
        entered.clear()
        feed(t, card("P1"))
        self.assertTrue(pump(entered.is_set))
        t._on_field_tag_request_timeout()
        self.gate.set()
        self.assertTrue(pump(lambda: t.banner.kind == "error"))
        self.assertIn("超时", t.banner.detail.text())
        feed(t, card("P1"), 3)
        self.assertFalse(t.btn_snap.isEnabled())
        t.banner.action.click()
        self.see("P1")
        self.assertEqual(len(self.lab.actions), 5)

    def test_hidden_page_disconnect_stale_sample_and_switched_registration(self):
        t = self.open()
        self.see("P1")
        t.hide()
        self.app.processEvents()
        self.assertFalse(t.auto.allowed())
        self.assertFalse(self.scanner.busy)
        t._show_preview_frame(card("P2"))
        self.assertFalse(self.scanner.busy)
        t.show()
        self.see("P2")
        t.set_registration({"id": 9, "display_name": "王小禾"})
        self.assertFalse(t.auto.allowed())
        self.see("P2")
        self.assertEqual(t._qr_info.photographer["id"], 9)
        self.scanner._last -= self.scanner.max_age + 1
        t.auto._last_frame -= self.scanner.max_age + 1
        t.snap()
        self.assertEqual(self.stream.shutters, [])
        t._refresh_capture_capacity()
        self.assertFalse(self.wf.active)
        self.see("P1")
        t._on_preview_cleared()
        self.assertFalse(t.auto.allowed())
        self.assertFalse(t.btn_snap.isEnabled() and t.auto.allowed())
        self.see("P1")
        self.db_path.rename(self.root / "changed.sqlite3")
        t.snap()
        self.assertFalse(t.auto.allowed())
        self.assertEqual(self.stream.shutters, [])
        self.assertFalse(t._save_root.exists())

    def test_scanner_is_single_flight_stale_results_and_duplicate_timestamps(self):
        t = self.open()
        from core.field_tag_lookup import detect_field_tag_qr
        started = threading.Event()

        def delayed(frame, max_side):
            started.set()
            self.gate.wait(5)
            return detect_field_tag_qr(frame, max_side=max_side)

        frame = card("P1")
        with patch("ui.preview_qr.detect_field_tag_qr", side_effect=delayed) as detect:
            t._show_preview_frame(frame)
            self.assertTrue(pump(started.is_set))
            for _ in range(24):
                t._show_preview_frame(frame)
            self.assertEqual(detect.call_count, 1)
            t.spike_panel.btn_reset.click()
            self.gate.set()
            self.assertTrue(pump(lambda: not self.scanner.busy))
            self.assertIsNone(self.scanner.code)
        stamp = time.perf_counter()
        self.assertTrue(self.scanner.offer(frame, stamp))
        self.assertTrue(pump(lambda: not self.scanner.busy))
        self.scanner._due = 0
        self.assertFalse(self.scanner.offer(frame, stamp))
        self.assertIsNone(self.scanner.stable)
        self.assertFalse(self.wf.active)

    def test_space_not_queued_no_autorepeat_and_controls_switch(self):
        t = self.open()
        self.assertTrue(t.spike_panel.btn_start.isHidden())
        QTest.keyClick(t.view, Qt.Key.Key_Space)
        self.see("P1")
        self.assertEqual(self.stream.shutters, [])
        QTest.keyPress(t.view, Qt.Key.Key_Space)
        self.wait_for_terminal()
        self.assertEqual(len(self.stream.shutters), 1)
        repeat = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space,
                           Qt.KeyboardModifier.NoModifier, " ", True, 6)
        self.app.sendEvent(t.view, repeat)
        QTest.keyRelease(t.view, Qt.Key.Key_Space)
        self.assertEqual(len(self.stream.shutters), 1)
        self.see("P2", state="error")
        QTest.keyClick(t.banner.action, Qt.Key.Key_Space)
        self.assertEqual(t._active_field_tag_code, "P1")
        self.assertEqual(len(self.stream.shutters), 1)
        from PyQt6.QtWidgets import QMessageBox
        with patch("ui.spike_panel.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            t.spike_panel.btn_reset.click()
        t.btn_prefix_manual.click()
        self.assertTrue(t.spike_panel.btn_start.isVisible())
        self.assertTrue(t.spike_panel.btn_reset.isVisible())
        self.assertTrue(t.banner.isHidden())

    def test_switch_tab_during_fresh_frame_aborts_early_no_write(self):
        t = self.open()
        self.see("P1")
        self.stream.before_shutter = lambda: self.gate.wait(5)
        t.snap()
        self.assertTrue(pump(lambda: bool(self.stream.shutters)))
        t.hide()
        self.gate.set()
        self.wait_for_terminal()
        self.assertEqual(self.events[-1].state, "capture_failed")
        self.assertFalse(t._save_root.exists())
        self.assertFalse(self.service.outbox.pending())
        t.show()
        self.see("P2")
        self.assertEqual(t._active_field_tag_code, "P2")


    def test_decoder_pause_with_live_stream_needs_new_samples_but_not_new_lookup(self):
        t = self.open(online=True)
        self.see("P1")
        self.shoot()
        self.scanner._last -= self.scanner.max_age + 1
        t.auto._last_frame = time.perf_counter()
        t._refresh_capture_capacity()
        self.assertFalse(t.btn_snap.isEnabled())
        feed(t, card("P1"), 2)
        t.snap()
        self.assertEqual(len(self.stream.shutters), 1)
        self.see("P1", state="locked", times=1)
        self.assertEqual(self.lab.actions, ["tag"])
        self.assertTrue(t.btn_snap.isEnabled())
