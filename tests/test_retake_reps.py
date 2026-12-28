"""逐张重拍与本机采样目标。临时目录中走真实 Qt 点击、取帧、保存和重试。"""
from __future__ import annotations

import json
import sqlite3
import time
import unittest
from unittest.mock import patch

from core.spike_workflow import SpikeWorkflow, StepStatus, validate_reps
from core.progress_sync import SyncService
import test_appearance
from test_capture_ui import pump
from test_qr_ui import QT_AVAILABLE

if QT_AVAILABLE:
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtTest import QTest
    from qr_frames import SimulatedStream, card, feed
    from ui.appearance import PREFERENCE
    from ui.repetitions import RepDialog, key, preferred_reps, set_reps


class RetakeStateTests(unittest.TestCase):
    def test_retake_middle_of_row_resumes_after_persist_and_ignores_late_events(self):
        wf = SpikeWorkflow()
        wf.start("tag", 4)
        wf.resize(4, {(1, "front"), (1, "side"), (3, "side")})
        old = wf.session_id
        pending = wf.current_step()
        with self.assertRaises(ValueError):
            wf.select_single_retake(2, "front")
        wf.select_single_retake(1, "side")
        self.assertEqual(wf.filename_for_current(), "tag_Rep1_side.png")
        self.assertEqual(wf.saved_count, 3)
        self.assertEqual(len(wf.missing()), 5)
        self.assertFalse(wf.apply_capture_result(old, "new", saved=True))
        with self.assertRaises(ValueError):
            wf.resize(2, set())
        wf.bind_capture("new")
        wf.apply_capture_result(wf.session_id, "new", passed=True, score=15)
        self.assertIsNone(wf.current_step())
        with self.assertRaises(ValueError):
            wf.cancel_single_retake()
        wf.apply_capture_result(wf.session_id, "new", save_failed=True)
        self.assertTrue(wf.retaking)
        wf.apply_capture_result(wf.session_id, "new", saved=True)
        self.assertIs(wf.current_step(), pending)
        self.assertEqual(wf.saved_count, 3)
        self.assertFalse(wf.retaking)
        self.assertEqual(wf.steps()[1].score, 15)

    def test_cancel_single_restores_both_positions_and_complete_row(self):
        wf = SpikeWorkflow()
        wf.start("tag", 2, start_side="", sides=("",))
        wf.resize(2, {(1, "")})
        old = wf.steps()
        wf.select_single_retake(1, "")
        wf.bind_capture("fail")
        wf.cancel_capture(wf.session_id, "fail")
        wf.cancel_single_retake()
        self.assertIs(wf.current_step(), old[1])
        self.assertIs(wf.steps()[0], old[0])
        wf.resize(1, {(1, "")})
        self.assertTrue(wf.is_complete())
        wf.select_single_retake(1, "")
        self.assertFalse(wf.is_complete())
        wf.cancel_single_retake()
        self.assertTrue(wf.is_complete())
        self.assertIsNone(wf.current_step())
        self.assertFalse(wf.retaking)

    def test_reps_range_and_live_capture_guard(self):
        for value in (0, -1, 21, False, True, 2.2, None, "3"):
            with self.assertRaises(ValueError):
                validate_reps(value)
        wf = SpikeWorkflow()
        wf.start("tag", 20)
        self.assertEqual(len(wf.steps()), 40)
        wf.bind_capture("job")
        with self.assertRaises(ValueError):
            wf.resize(2, set())
        wf.apply_capture_result(wf.session_id, "job", passed=True)
        with self.assertRaises(ValueError):
            wf.resize(1, set())
        wf.apply_capture_result(wf.session_id, "job", saved=True)
        wf.resize(1, {(1, "front")})
        self.assertEqual(wf.current_step().side, "side")
        self.assertEqual(wf.steps()[0].status, StepStatus.PASSED)


class RetakeRepTests(test_appearance.AppearanceFixture):
    def start(self, mode="wheat", count=None, *, qr=False, theme="light"):
        self.settings.setValue(PREFERENCE, theme)
        if count is not None:
            self.settings.setValue(key(mode), count)
        w = self.register()
        w.tabs.setCurrentIndex(int(mode == "grain"))
        t = w.tabs.currentWidget()
        stream = SimulatedStream(t, card("P1"))
        if qr:
            t.btn_prefix_qr.click()
            feed(t, stream.frame, timeout=12)
        else:
            t.le_prefix.setText("P1")
            t.spike_panel.btn_start.click()
        wf = t.spike_panel.workflow
        self.assertTrue(pump(lambda: wf.active and t.btn_snap.isEnabled(), 12))
        return t, stream, wf

    def shoot(self, t, n, *, space=False):
        wf, stream = t.spike_panel.workflow, t._stream
        before = len(stream.shutters)
        stream.frame = card("P1", mark=before * 23 + 10)
        if t.auto.enabled:
            # 模拟连续取流。慢速桌面可能在布局或查询时消耗掉上一批帧的有效期。
            # 使用新的识别结果后才允许按一次快门，保留生产环境的过期和挂牌检查。
            deadline = time.monotonic() + 12
            scanner = t.auto.scanner
            while time.monotonic() < deadline:
                feed(t, stream.frame, timeout=12)
                if (t.btn_snap.isEnabled() and t.auto.matched()
                        and time.perf_counter() - scanner._last < scanner.max_age / 2):
                    break
            else:
                self.fail("未能在连续取流中取得新鲜、匹配的挂牌")
        else:
            self.assertTrue(pump(t.btn_snap.isEnabled, 10))
        if space:
            t.view.setFocus()
            QTest.keyClick(t.view, Qt.Key.Key_Space)
        else:
            t.btn_snap.click()
        self.assertTrue(pump(lambda: len(stream.shutters) == before+1 and not t._pending()
                             and not t._snap_in_flight and wf.saved_count == n
                             and not wf.single_retake, 15), (t._err.call_args, wf.steps()))
        t._err.assert_not_called()

    def photo(self, t, rep, side="", *, enabled=True):
        g = t.gallery
        idx = next(g.model.index(i) for i, e in enumerate(g.model.entries)
                   if (e.rep, e.side or "") == (rep, side))
        self.assertTrue(idx.isValid())
        g.list.scrollTo(idx)
        QTest.qWait(40)
        pos = g.list.visualRect(idx).center()
        self.assertEqual(g.list.indexAt(pos), idx)
        QTest.mouseClick(g.list.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pos)
        v = g.viewer
        self.assertTrue(pump(lambda: v.isVisible() and v.retake_control.ready, 12))
        self.assertLessEqual(v.frameGeometry().height(), t.window().screen().availableGeometry().height())
        self.assertEqual((v.entry.rep, v.entry.side or ""), (rep, side))
        if enabled:
            self.assertTrue(pump(v.retake.isEnabled, 3), v.retake.toolTip())
        else:
            self.assertFalse(v.retake.isEnabled())
        return v

    def choose(self, t, rep, side=""):
        v = self.photo(t, rep, side)
        count = len(t._stream.shutters)
        QTest.keyClick(v.view, Qt.Key.Key_Space)
        self.assertEqual(len(t._stream.shutters), count)
        self.assertTrue(v.isVisible())
        QTest.mouseClick(v.retake, Qt.MouseButton.LeftButton)
        wf = t.spike_panel.workflow
        self.assertTrue(pump(lambda: wf.single_retake and not v.isVisible(), 10),
                        (v.retake.toolTip(), t._err.call_args))
        self.assertEqual((wf.current_step().rep, wf.current_step().side), (rep, side))
        self.assertEqual(len(t._stream.shutters), count)
        self.assertTrue(wf.current_step().selected_retake)
        self.assertFalse(t.spike_panel.edit_reps.isEnabled())

    def test_click_retake_one_side_then_resume_exact_next_position(self):
        t, stream, wf = self.start()
        for i in range(1, 4):
            self.shoot(t, i)
        pending = wf.current_step()
        files = {p: p.read_bytes() for p in t._save_dir.glob("*.png")}
        self.assertEqual(len(files), 3)
        target = t._row_storage.photo_path(1, "side")
        self.choose(t, 1, "side")
        self.assertEqual(t.btn_snap.text(), "确认重拍")
        self.assertEqual(t.banner.cancel.text(), "取消重拍")
        self.assertEqual(target.read_bytes(), files[target])
        self.assertTrue(t.banner.cancel.isVisible())
        QTest.mouseClick(t.banner.cancel, Qt.MouseButton.LeftButton)
        self.assertFalse(wf.retaking)
        self.assertIs(wf.current_step(), pending)
        self.assertEqual(len(stream.shutters), 3)
        self.choose(t, 1, "side")
        self.shoot(t, 3, space=True)
        self.assertEqual(len(stream.shutters), 4)
        self.assertIs(wf.current_step(), pending)
        self.assertEqual((pending.rep, pending.side), (2, "side"))
        self.assertEqual({p for p in files if p.read_bytes() != files[p]}, {target})
        self.assertEqual(set(t._save_dir.glob("*.png")), set(files))
        self.assertTrue(t.spike_panel.edit_reps.isEnabled())

    def test_single_grain_after_automatic_clear_uses_fresh_tag_validation(self):
        t, stream, wf = self.start("grain", 1, theme="classic")
        self.shoot(t, 1)
        self.assertTrue(wf.is_complete())
        target = t._row_storage.photo_path(1, "")
        old = target.read_bytes()
        self.assertTrue(pump(lambda: not wf.active, 6))
        self.assertEqual(t.le_prefix.text(), "")
        with patch.object(t, "_lookup_field_tag", wraps=t._lookup_field_tag) as lookup:
            self.choose(t, 1)
            lookup.assert_called_once()
        self.assertEqual(t._active_field_tag_code, "P1")
        self.assertEqual(wf.saved_count, 1)
        self.shoot(t, 1)
        self.assertNotEqual(target.read_bytes(), old)
        self.assertTrue(wf.is_complete())
        self.assertEqual(len(stream.shutters), 2)

    def test_custom_after_clear_checks_group_before_single_and_selected_retake(self):
        w = self.register()
        t = w.wheat_tab
        stream = SimulatedStream(t, card())
        t.btn_prefix_custom.click()
        set_reps(t, 1)
        t.le_population.setText("验证组")
        t.le_prefix.setText("无挂牌-1")
        t.spike_panel.btn_start.click()
        wf = t.spike_panel.workflow
        self.shoot(t, 1)
        self.shoot(t, 2)
        front = t._row_storage.photo_path(1, "front")
        side = t._row_storage.photo_path(1, "side")
        first, second = front.read_bytes(), side.read_bytes()
        self.assertTrue(pump(lambda: not wf.active, 6))
        t.le_population.setText("其他群体")
        self.photo(t, 1, "side", enabled=False).close()
        t.le_population.setText("验证组")
        with patch.object(t, "_lookup_field_tag") as lookup:
            self.choose(t, 1, "side")
            lookup.assert_not_called()
        self.assertEqual(t.capture_info.population_name, "验证组")
        self.shoot(t, 2)
        self.assertEqual(front.read_bytes(), first)
        self.assertNotEqual(side.read_bytes(), second)
        second = side.read_bytes()
        self.assertTrue(pump(lambda: not wf.active, 6))
        t.le_prefix.setText("无挂牌-1")
        t.spike_panel.btn_start.click()
        self.assertTrue(wf.is_complete())
        self.assertFalse(t.btn_snap.isEnabled())
        self.assertTrue(pump(lambda: t.banner.kind == "complete"))

        def select():
            dialog = self.app.activeModalWidget()
            dialog.boxes[1, "front"].click()
            dialog.confirm.click()

        QTimer.singleShot(20, select)
        t.banner.action.click()
        self.assertEqual(len(stream.shutters), 3)
        self.shoot(t, 2)
        self.assertNotEqual(front.read_bytes(), first)
        self.assertEqual(side.read_bytes(), second)
        self.assertFalse(w.reporter.outbox.pending())

    def change(self, tab, n, *, restore=False, cancel=False):
        result = {}
        def operate():
            d = self.app.activeModalWidget()
            try:
                self.assertIsInstance(d, RepDialog)
                if restore:
                    d.restore.click()
                else:
                    d.amount.selectAll()
                    QTest.keyClicks(d.amount, str(n))
                self.assertEqual(d.amount.value(), n)
                self.assertEqual((d.minus.isEnabled(), d.plus.isEnabled()), (n > 1, n < 20))
                self.assertIn(f"共 {n * (2 if tab.mode == 'wheat' else 1)} 张", d.summary.text())
                self.assertTrue(d.sizeHint().height() <= 480)
                self.assertTrue(d.apply.isEnabled())
                result["note"] = d.note.text()
                QTest.mouseClick(d.cancel if cancel else d.apply, Qt.MouseButton.LeftButton)
            except BaseException as exc:
                result["error"] = exc
                if d:
                    d.reject()
        old = tab.reps
        tab._refresh_capture_capacity()
        self.assertTrue(tab.spike_panel.edit_reps.isEnabled())
        QTimer.singleShot(60, operate)
        QTest.mouseClick(tab.spike_panel.edit_reps, Qt.MouseButton.LeftButton)
        if "error" in result:
            raise result["error"]
        self.assertEqual(tab.reps, old if cancel else n)
        self.assertEqual(tab.spike_panel.sp_total.value(), tab.reps)
        self.assertTrue(pump(tab.window().isActiveWindow, 4))
        if tab.spike_panel.workflow.active:
            self.assertTrue(pump(tab.view.hasFocus, 4))
        return result["note"]

    def test_both_targets_can_be_set_before_start_cancelled_restored_and_reopened(self):
        self.settings.setValue(key("grain"), 90)
        self.settings.setValue(key("wheat"), "0")
        self.assertEqual(preferred_reps("grain", self.settings), 3)
        self.assertEqual(preferred_reps("wheat", self.settings), 5)
        w = self.register()
        self.change(w.wheat_tab, 20, cancel=True)
        self.assertEqual(w.wheat_tab.reps, 5)
        self.change(w.wheat_tab, 1)
        self.select("classic")
        self.assertEqual(w.wheat_tab.reps, 1)
        self.assertEqual(w.wheat_tab.spike_panel.sp_total.value(), 1)
        w.tabs.setCurrentIndex(1)
        self.change(w.grain_tab, 20)
        self.select("dark")
        self.assertEqual(w.grain_tab.reps, 20)
        self.assertEqual(w.wheat_tab.reps, 1)
        self.close_window()
        w = self.open_window()
        self.assertEqual((w.wheat_tab.reps, w.grain_tab.reps), (1, 20))
        self.change(w.wheat_tab, 5, restore=True)
        w.tabs.setCurrentIndex(1)
        self.change(w.grain_tab, 3, restore=True)
        self.assertEqual((w.wheat_tab.reps, w.grain_tab.reps), (5, 3))

    def test_lower_goal_keeps_all_files_then_growing_resumes_first_hole(self):
        t, stream, wf = self.start(theme="dark")
        for i in range(1, 4):
            self.shoot(t, i)
        files = {p: p.read_bytes() for p in t._save_dir.glob("*.png")}
        self.assertIn("保留", self.change(t, 1))
        self.assertEqual((wf.saved_count, wf.total, t.gallery.total), (2, 1, 1))
        self.assertTrue(wf.is_complete())
        self.assertFalse(t.btn_snap.isEnabled())
        self.assertTrue(t.gallery._complete)
        v = self.photo(t, 2, "front", enabled=False)
        self.assertIn("范围外", v.retake.toolTip())
        v.close()
        self.change(t, 20)
        self.assertEqual(wf.saved_count, 3)
        self.assertEqual((wf.current_step().rep, wf.current_step().side), (2, "side"))
        self.assertEqual(len(t.spike_panel._cells), 40)
        self.assertFalse(t.gallery._complete)
        self.assertEqual({p: p.read_bytes() for p in t._save_dir.glob("*.png")}, files)
        self.window.resize(1000, 600)
        self.select("classic")
        self.assertEqual(len(t.spike_panel._cells), 40)
        self.assertEqual(t.spike_panel.sp_total.value(), 20)
        self.assertEqual(len(stream.shutters), 3)
        self.choose(t, 2, "front")
        self.select("light")
        self.assertTrue(wf.single_retake)
        self.assertEqual(len(t.spike_panel._cells), 40)
        self.assertTrue(t.banner.cancel.isVisible())
        t.banner.cancel.click()
        self.shoot(t, 4)
        self.assertEqual(t.gallery.total, 20)
        self.assertTrue(all(p.read_bytes() == data for p, data in files.items()))

    def test_quality_failure_write_failure_and_retry_leave_original_until_save(self):
        t, stream, wf = self.start("grain", theme="dark")
        self.shoot(t, 1)
        path = t._row_storage.photo_path(1, "")
        old = path.read_bytes()
        self.choose(t, 1)
        stream.frame = card("P1", mark=140)
        with patch.object(t.brisque, "score_prepared", return_value=99.9):
            t.btn_snap.click()
            self.assertTrue(pump(lambda: len(stream.shutters) == 2 and not t._pending(), 10))
        self.assertTrue(wf.single_retake)
        self.assertTrue(t.banner.cancel.isVisible())
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(wf.saved_count, 1)
        with patch.object(t.pipeline, "_saver", side_effect=OSError("模拟写盘失败")):
            t.btn_snap.click()
            self.assertTrue(pump(lambda: t.pipeline.has_failures and t.gallery.retry.isVisible(), 10))
        self.assertFalse(t.spike_panel.edit_reps.isEnabled())
        self.assertFalse(t.banner.cancel.isVisible())
        self.assertEqual(path.read_bytes(), old)
        with self.assertRaises(ValueError):
            set_reps(t, 4)
        t.gallery.retry.click()
        self.assertTrue(pump(lambda: not t._pending() and not wf.retaking, 12))
        self.assertNotEqual(path.read_bytes(), old)
        self.assertEqual(len(stream.shutters), 3)
        self.assertEqual(wf.saved_count, 1)
        self.assertEqual(wf.current_step().rep, 2)
        self.assertEqual([p for p in path.parent.iterdir() if p.suffix == ".png"], [path])

    def test_viewer_navigation_and_changed_file_are_checked_at_selection_and_shutter(self):
        t, stream, wf = self.start()
        self.shoot(t, 1)
        self.shoot(t, 2)
        v = self.photo(t, 1, "front")
        v.next.click()
        self.assertTrue(pump(v.retake.isEnabled, 10))
        self.assertEqual(v.entry.side, "side")
        path = v.entry.path
        old = path.read_bytes()
        path.write_bytes(old + b"changed")
        v.retake.click()
        self.assertTrue(v.isVisible())
        self.assertFalse(v.retake.isEnabled())
        self.assertIn("变化", v.retake.toolTip())
        self.assertFalse(wf.retaking)
        v.close()
        path.write_bytes(old)
        self.choose(t, 1, "side")
        path.write_bytes(old + b"changed-after-confirmation")
        t.btn_snap.click()
        self.assertTrue(pump(lambda: not t._pending() and not t._snap_in_flight, 10))
        self.assertTrue(wf.single_retake)
        self.assertEqual(path.read_bytes(), old + b"changed-after-confirmation")
        self.assertEqual(wf.saved_count, 2)
        t.banner.cancel.click()
        self.assertFalse(wf.retaking)
        self.assertEqual(wf.current_step().rep, 2)

    def test_wrong_qr_cannot_replace_image_or_advance_position(self):
        t, stream, wf = self.start(qr=True)
        self.shoot(t, 1)
        path = t._row_storage.photo_path(1, "front")
        old = path.read_bytes()
        feed(t, stream.frame, timeout=12)
        self.choose(t, 1, "front")
        feed(t, stream.frame, timeout=12)
        self.assertTrue(pump(t.btn_snap.isEnabled, 10))
        stream.frame = card("P2")
        t.btn_snap.click()
        self.assertTrue(pump(lambda: len(stream.shutters) == 2 and not t._pending(), 10))
        self.assertTrue(wf.single_retake)
        self.assertEqual(t._active_field_tag_code, "P1")
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(t.btn_snap.isEnabled())
        self.assertTrue(t.banner.cancel.isVisible())
        t.banner.cancel.click()
        self.assertFalse(wf.retaking)
        self.assertEqual(wf.current_step().side, "side")
        self.assertTrue(t.spike_panel.locked)
        self.assertEqual(len(stream.shutters), 2)

    def test_invalid_input_cannot_be_silently_truncated_to_a_smaller_goal(self):
        w = self.open_window()
        t = w.wheat_tab
        d = RepDialog(t)
        try:
            d.show()
            for bad in ("0", "21", "99", "1.5", "-1", "", "abc", "200"):
                d.amount.setText(bad)
                self.assertIsNone(d.amount.value())
                self.assertFalse(d.apply.isEnabled())
                self.assertIn("整数", d.summary.text())
                self.assertEqual(t.reps, 5)
            d.restore.click()
            self.assertEqual(d.amount.value(), 5)
            self.assertFalse(d.apply.isEnabled())
            d.plus.click()
            self.assertEqual(d.amount.value(), 6)
            QTest.keyClick(d.amount, Qt.Key.Key_Down)
            self.assertEqual(d.amount.value(), 5)
            d.minus.click()
            self.assertEqual(d.amount.value(), 4)
            d.amount.selectAll()
            QTest.keyClicks(d.amount, "21")
            self.assertEqual(d.amount.text(), "21")
            self.assertFalse(d.apply.isEnabled())
        finally:
            d.reject()
            d.deleteLater()

    def test_rep_dialog_discards_old_qr_evidence_without_dropping_the_row(self):
        t, stream, wf = self.start("grain", qr=True)
        self.shoot(t, 1)
        before = t._row_storage
        feed(t, stream.frame, timeout=12)
        self.change(t, 1)
        self.assertTrue(wf.active and wf.is_complete())
        self.assertEqual(t._row_storage, before)
        self.assertFalse(t.auto.matched())
        self.assertFalse(t.btn_snap.isEnabled())
        self.change(t, 9)
        self.assertTrue(wf.active)
        self.assertFalse(t.btn_snap.isEnabled())
        self.assertEqual((wf.saved_count, wf.current_step().rep), (1, 2))
        feed(t, stream.frame, timeout=12)
        self.assertTrue(pump(t.btn_snap.isEnabled, 10))
        self.assertEqual(t._active_field_tag_code, "P1")
        self.assertEqual(len(stream.shutters), 1)

    def test_disk_resume_later_slot_can_be_replaced_without_filling_an_earlier_hole(self):
        t, stream, wf = self.start("grain", count=2)
        self.shoot(t, 1)
        first = t._row_storage.photo_path(1, "")
        later = t._row_storage.photo_path(8, "")
        later.write_bytes(first.read_bytes())
        original = first.read_bytes()
        self.change(t, 9)
        self.assertTrue(pump(lambda: any(e.rep == 8 for e in t.gallery.entries.values()), 12))
        self.assertEqual(wf.steps()[7].status, StepStatus.SKIPPED)
        self.assertEqual(wf.current_step().rep, 2)
        self.choose(t, 8)
        self.assertIn("待重拍 Rep8", t.auto.unfinished())
        self.assertIn("缺少 Rep2", t.auto.unfinished())
        self.shoot(t, 2, space=True)
        self.assertEqual(wf.current_step().rep, 2)
        self.assertEqual(first.read_bytes(), original)
        self.assertNotEqual(later.read_bytes(), original)
        self.assertEqual(len(stream.shutters), 2)

    def test_active_edit_syncs_without_shutter_and_replays_after_restart(self):
        t, stream, wf = self.start(theme="dark")
        reporter = t.reporter
        self.shoot(t, 1)
        first = json.loads(reporter.outbox.pending()[0][1])
        self.assertNotIn("target_reps", first)
        self.change(t, 7, cancel=True)
        self.assertEqual(reporter.outbox.summary(), (1, ""))
        self.change(t, 8)
        self.assertEqual(len(stream.shutters), 1)
        self.assertEqual(wf.saved_count, 1)
        self.shoot(t, 2)
        self.change(t, 1)
        self.assertTrue(wf.is_complete())
        self.assertEqual(len(stream.shutters), 2)
        original = [json.loads(r[1]) for r in reporter.outbox.pending()]
        self.assertEqual([r.get("target_reps") for r in original], [None, 8, 8, 1])
        self.assertEqual(len({r["capture_id"] for r in original}), 4)
        for name in ("person_name", "device_id", "field_tag_code", "planting_entry_id",
                     "person_id", "global_material_id", "section_id", "mode"):
            self.assertEqual({r[name] for r in original}, {first[name]})
        for i in (1, 3):
            self.assertEqual(original[i]["record_type"], "rep_target")
            self.assertFalse({"filename", "side", "rep"} & original[i].keys())
        self.assertNotIn("record_type", original[2])
        self.assertEqual(original[2]["side"], "side")
        self.assertFalse(reporter.outbox.pending(legacy_only=True))
        with reporter.outbox.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE state='device_pending'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE state='target_pending'").fetchone()[0], 3)
        self.close_window()
        restarted = SyncService(self.root / "queue", start=False, device=self.lab.start())
        self.addCleanup(restarted.close)
        responses = []

        def handle(action, payload):
            if action == "status":
                return 200, {"grant": self.lab.grant, "issuer": self.lab.public}
            self.assertEqual(action, "batch")
            self.assertEqual(payload["target_version"], 1)
            responses.append(payload["records"])
            reply = [{"capture_id": r["capture_id"], "status": "accepted"} for r in payload["records"]]
            if len(responses) == 1:
                return 200, {"results": reply}  # 旧响应没有确认 Rep 协议。
            if len(responses) == 2:
                reply[-1].update(status="rejected", detail="目标冲突")
            return 200, {"target_version": 1, "results": reply}

        self.lab.handler = handle
        self.assertFalse(restarted.sync_once())
        self.assertEqual(restarted.outbox.summary(), (4, ""))
        self.assertTrue(restarted.sync_once())
        self.assertEqual(restarted.outbox.summary(), (1, "目标冲突"))
        restarted.retry()
        self.assertTrue(restarted.sync_once())
        self.assertEqual(restarted.outbox.summary(), (0, ""))
        self.assertEqual(responses, [original, original, [original[-1]]])

    def test_preset_waits_for_saved_photo_and_survives_restart_and_switches(self):
        w = self.register()
        self.change(w.wheat_tab, 8)
        w.tabs.setCurrentIndex(1)
        self.change(w.grain_tab, 6)
        self.assertEqual(w.reporter.outbox.summary()[0], 0)
        self.close_window()
        t, stream, wf = self.start("grain", qr=True, theme="classic")
        self.assertEqual(wf.total, 6)
        self.assertEqual(t.reporter.outbox.summary()[0], 0)
        self.shoot(t, 1)
        self.change(t, 1)
        self.assertTrue(wf.is_complete())
        self.change(t, 3, restore=True)
        self.assertEqual((wf.current_step().rep, len(stream.shutters)), (2, 1))
        self.select("light")
        self.shoot(t, 2)
        records = [json.loads(r[1]) for r in t.reporter.outbox.pending()]
        self.assertEqual([r.get("target_reps") for r in records], [6, 1, 3, 3])
        self.assertEqual([r.get("rep") for r in records], [1, None, None, 2])
        self.assertEqual({r["mode"] for r in records}, {"grain"})
        self.assertEqual(self.window.wheat_tab.reps, 8)

    def test_frames_after_idle_gap_still_need_fresh_confirmation(self):
        t, stream, wf = self.start("grain", qr=True)
        self.shoot(t, 1)
        old = wf.session_id
        t.auto._last_frame -= t.auto.scanner.max_age + 1
        feed(t, stream.frame, count=1)
        self.assertFalse(t.auto.allowed())
        self.assertEqual(wf.session_id, old)
        self.assertEqual(len(stream.shutters), 1)
        feed(t, stream.frame, timeout=12)
        self.assertTrue(pump(t.btn_snap.isEnabled))
        self.assertEqual(t.reporter.outbox.summary()[0], 1)

    def test_unwritable_adjustment_is_not_applied_and_bad_registration_cannot_sync(self):
        t, stream, wf = self.start("grain")
        self.shoot(t, 1)
        before = (t.reps, wf.total, wf.session_id, wf.current_step(), t.reporter.outbox.pending())
        with patch.object(t.reporter.outbox, "enqueue", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaisesRegex(ValueError, "本地同步队列"):
                set_reps(t, 4)
        with patch.object(t, "_person", {"id": 99, "display_name": "其他人"}):
            with self.assertRaisesRegex(ValueError, "拍摄人"):
                set_reps(t, 4)
        self.assertEqual((t.reps, wf.total, wf.session_id, wf.current_step(), t.reporter.outbox.pending()), before)
        self.assertEqual(len(stream.shutters), 1)
        self.assertFalse(self.settings.contains(key("grain")))
        self.assertTrue(set_reps(t, 4))
        self.assertFalse(set_reps(t, 4))
        self.assertEqual(t.reporter.outbox.summary()[0], 2)

    def test_preview_follows_available_area_and_preserves_deliberate_zoom(self):
        t, stream, _ = self.start("grain")
        self.shoot(t, 1)
        v = self.photo(t, 1)
        view = v.view

        def fits():
            area = view.viewport().size()
            size = view.transform().mapRect(v.item.boundingRect()).size()
            gap = min(area.width() - size.width(), area.height() - size.height())
            return 0 <= gap <= 6 and not (view.verticalScrollBar().isVisible()
                                          or view.horizontalScrollBar().isVisible())

        v.fit.click()
        self.assertTrue(pump(fits, 2))
        height = v.height()
        v.resize(v.width(), 310)
        self.assertTrue(pump(fits, 2))
        v.plus.click()
        zoom = view.transform().m11()
        v.resize(v.width(), height)
        QTest.qWait(50)
        self.assertEqual(view.transform().m11(), zoom)
        v.actual.click()
        self.assertTrue(pump(lambda: v.retake_control.ready and view.transform().isIdentity(), 5))
        v.resize(v.width(), 320)
        QTest.qWait(50)
        self.assertTrue(view.transform().isIdentity())
        v.fit.click()
        self.assertTrue(pump(fits, 2))
        self.assertEqual(len(stream.shutters), 1)
        v.reject()

    def test_preview_after_last_shot_pauses_reset_and_never_shoots_on_its_own(self):
        t, stream, wf = self.start("grain", count=1)
        t.spike_panel._AUTO_RESET_DELAY_MS = 3500
        self.shoot(t, 1)
        self.assertTrue(t.spike_panel.auto_reset_pending)
        v = self.photo(t, 1)
        self.assertFalse(t.spike_panel.auto_reset_pending)
        self.assertTrue(v.info.isVisible())
        self.assertIn("Rep1.png", v.info.toolTip())
        self.assertNotIn(".png", v.title.text())
        self.assertFalse(v.versions.isVisible() or v.variant.isVisible())
        v.reject()
        self.assertTrue(t.spike_panel.auto_reset_pending)
        self.choose(t, 1)
        self.assertFalse(t.spike_panel.auto_reset_pending)
        self.assertFalse(wf.is_complete())
        t.window().activateWindow()
        t.banner.cancel.setFocus()
        self.assertTrue(pump(t.banner.cancel.hasFocus, 5))
        QTest.keyClick(t.banner.cancel, Qt.Key.Key_Space)
        self.assertTrue(wf.is_complete())
        self.assertFalse(wf.retaking)
        self.assertEqual(len(stream.shutters), 1)

    def test_raw_copy_or_wrong_folder_disallows_overwrite(self):
        t, stream, wf = self.start()
        self.shoot(t, 1)
        photo = t._row_storage.photo_path(1, "front")
        raw = photo.with_stem(photo.stem + "_raw")
        raw.write_bytes(photo.read_bytes())
        v = self.photo(t, 1, "front", enabled=False)
        self.assertIn("副本", v.retake.toolTip())
        v.close()
        raw.unlink()
        directory = t._save_dir
        t._save_dir = self.root
        try:
            v = self.photo(t, 1, "front", enabled=False)
            self.assertIn("目录", v.retake.toolTip())
            v.close()
        finally:
            t._save_dir = directory
        self.assertFalse(wf.retaking)
        self.assertEqual(len(stream.shutters), 1)
