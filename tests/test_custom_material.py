"""自定义材料只落本机。仅使用临时目录、虚构登记人和无二维码的模拟帧。"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox

from capture_fixtures import tag_info
from core.capture_storage import MARKER, StorageError, prepare_row_storage
from core.custom_material import CustomMaterial
from qr_frames import SimulatedStream, card
from test_acquisition_metadata import xmp_json
from test_appearance import AppearanceFixture
from test_capture_ui import pump
from ui.repetitions import RepDialog, key, set_reps


class CustomStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.info = CustomMaterial("试验群 1", "A-001", 1, "张三")

    def prepare(self, info=None, **options):
        params = dict(info=info or self.info, mode="wheat", extension="png")
        return prepare_row_storage(self.root, **{**params, **options})

    def test_user_text_is_validated_before_creating_directories(self):
        for bad in ("", "  ", ".", "..", "a/b", "a\\b", "D:1", "a?b", "a*b",
                    "a\x00b", "NUL", "CON.txt", "COM¹", "LPT1 .jpg", "A.", "a"*256):
            for field in ("population_name", "accession_no"):
                with self.subTest(text=bad, field=field), self.assertRaises(ValueError):
                    self.prepare(replace(self.info, **{field: bad}))
        self.assertFalse(list(self.root.iterdir()))
        with self.assertRaises(StorageError):
            self.prepare(replace(self.info, accession_no="试" * 100))

    def test_custom_first_and_tag_first_keep_tag_root_and_rows_separate(self):
        base = self.root
        for first in ("custom", "tag"):
            with self.subTest(first=first):
                self.root = base / first
                tag = tag_info(number="A", group=self.info.population_name)
                custom = replace(self.info, accession_no=tag.filename_prefix)
                self.prepare(custom if first == "custom" else tag)
                tagged = self.prepare(tag)
                binding = (self.root / MARKER).read_bytes()
                local = self.prepare(custom)
                self.assertEqual(local.prefix, tagged.prefix)
                self.assertEqual(local.folder.parent, self.root / "自定义材料")
                self.assertEqual(tagged.folder.parent, self.root)
                self.assertEqual(binding, (self.root / MARKER).read_bytes())
                tagged.photo_path(1, "front").write_bytes(b"original")
                self.assertFalse(local.existing([(1, "front")]))
                with self.assertRaises(StorageError):
                    self.prepare(tag_info(plan=42))

    def test_resume_uses_same_group_material_person_and_mode(self):
        draft = self.prepare(reserve=False)
        self.assertFalse(list(self.root.iterdir()))
        local = self.prepare()
        self.assertEqual(draft, local)
        self.assertEqual(local.folder.name, "试验群 1_麦穗_张三")
        local.photo_path(2, "side").write_bytes(b"stored")
        same = self.prepare(replace(self.info, accession_no=" A-001 "), extension="JPG")
        self.assertEqual(same.extension, "png")
        self.assertEqual(same.existing([(1, "front"), (2, "side")]), {(2, "side")})
        other = self.prepare(replace(self.info, accession_no="A-002"), extension="jpg")
        self.assertEqual(other.folder, same.folder)
        self.assertEqual(other.extension, "jpg")
        self.assertFalse(other.existing([(2, "side")]))
        folders = {local.folder, self.prepare(mode="grain").folder,
                   self.prepare(replace(self.info, population_name="试验群 2")).folder,
                   self.prepare(replace(self.info, photographer_id=9)).folder}
        self.assertEqual(len(folders), 4)
        self.assertEqual(self.prepare(replace(self.info, photographer_name="改名")).folder, local.folder)
        with self.assertRaises(StorageError):
            self.prepare(replace(self.info, accession_no="a-001"))
        self.assertEqual(self.prepare(replace(self.info, accession_no="e\u0301")),
                         self.prepare(replace(self.info, accession_no="é")))

    def test_refuse_unknown_photos_corrupt_indices_and_nested_root(self):
        storage = self.prepare()
        unknown = storage.folder / "B_Rep1_front.png"
        unknown.write_bytes(b"original")
        with self.assertRaises(StorageError):
            self.prepare(replace(self.info, accession_no="B"))
        self.assertEqual(unknown.read_bytes(), b"original")
        index = storage.folder / ".capture-rows.json"
        data = json.loads(index.read_text("utf-8"))
        data["rows"]["A-001"]["prefix"] = "B"
        index.write_text(json.dumps(data), "utf-8")
        with self.assertRaises(StorageError):
            self.prepare()
        index.write_text("not JSON", "utf-8")
        with self.assertRaises(StorageError):
            self.prepare()
        self.root = storage.folder
        with self.assertRaises(StorageError):
            self.prepare()

    def test_unmarked_or_unrelated_content_does_not_relax_tag_protection(self):
        self.prepare()
        (self.root / "other.png").touch()
        with self.assertRaises(StorageError):
            self.prepare(tag_info())
        self.assertFalse((self.root / MARKER).exists())


class CustomCaptureTests(AppearanceFixture):
    def enter(self, tab, group="试验组 A", material="样品 01"):
        tab.btn_prefix_custom.click()
        tab.le_population.setText(group)
        tab.le_prefix.setText(material)
        tab.spike_panel.btn_start.click()
        self.assertTrue(tab.spike_panel.workflow.active)

    def shoot(self, tab, count):
        self.assertTrue(pump(tab.btn_snap.isEnabled, 8))
        tab.btn_snap.click()
        self.assertTrue(pump(lambda: not tab._pending() and tab.spike_panel.workflow.saved_count == count, 10),
                        tab._err.call_args)

    def reset(self, tab):
        with patch("PyQt6.QtWidgets.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            tab.spike_panel.btn_reset.click()
        self.assertFalse(tab.spike_panel.workflow.active)

    def test_custom_enter_space_save_metadata_and_resume_without_lookup_or_queue(self):
        w = self.register()
        t = w.wheat_tab
        wf = t.spike_panel.workflow
        stream = SimulatedStream(t, card())
        t._lookup_field_tag = Mock(side_effect=AssertionError("不能查询挂牌"))
        t.btn_prefix_custom.click()
        self.assertTrue(t.le_population.isVisible())
        t.le_population.setText(" 试验组 A ")
        QTest.keyClick(t.le_population, Qt.Key.Key_Return)
        self.assertFalse(wf.active)
        t.le_prefix.setText("样品 01")
        QTest.keyClick(t.le_prefix, Qt.Key.Key_Return)
        self.assertTrue(wf.active)
        self.assertTrue(t.btn_snap.isEnabled())
        self.assertFalse(t.le_population.isEnabled())
        self.assertFalse(t.btn_prefix_manual.isEnabled())
        self.assertFalse(w.tag_source.registration.name.isEnabled())
        self.assertIsNone(t._qr_info)
        self.assertIsNone(t._active_field_tag_code)
        self.assertIsNone(t._report_context)
        self.assertFalse(stream.shutters)
        self.assertEqual(t._save_dir, self.root / "wheat" / "自定义材料" / "试验组 A_麦穗_林示例")
        QTest.keyClick(t.view, Qt.Key.Key_Space)
        self.assertTrue(pump(lambda: not t._pending() and wf.saved_count == 1, 10), t._err.call_args)
        first = t._save_dir / "样品 01_Rep1_front.png"
        _, types, blocks = cv2.imdecodeWithMetadata(np.fromfile(str(first), np.uint8))
        meta = xmp_json(bytes(blocks[list(types).index(cv2.IMAGE_METADATA_XMP)]).rstrip(b"\x00"))
        self.assertEqual(meta["sample"], dict(prefix_source="custom", field_tag_code=None,
                                              accession_no="样品 01", filename_prefix="样品 01"))
        self.assertEqual(meta["planting"]["source_reference"]["kind"], "custom")
        self.assertEqual(meta["planting"]["population_name"], "试验组 A")
        self.assertEqual(meta["planting"]["photographer"], t._person)
        self.assertNotIn("planting_entry_id", meta["planting"])
        self.assertNotIn("offline_exported_at", meta["planting"])
        self.assertEqual(meta["workflow"]["side"], "front")
        old = first.read_bytes()
        self.reset(t)
        self.assertEqual(t.le_population.text(), "试验组 A")
        self.assertEqual(t.le_prefix.text(), "")
        t.cb_format.setCurrentText("JPG")
        self.enter(t, group="另一个群体")
        self.assertEqual(wf.saved_count, 0)
        self.reset(t)
        self.enter(t)
        self.assertEqual(t.cb_format.currentText(), "PNG")
        self.assertEqual(wf.current_step().side, "side")
        self.shoot(t, 2)
        self.assertTrue((first.parent / "样品 01_Rep1_side.png").is_file())
        self.assertEqual(first.read_bytes(), old)
        self.reset(t)
        self.assertEqual(t.cb_format.currentText(), "JPG")
        t._lookup_field_tag.assert_not_called()
        self.assertFalse(w.reporter.outbox.pending())
        self.assertFalse(self.lab.actions)

    def test_custom_rep_preferences_and_identity_survive_layout_and_switch(self):
        w = self.register()
        t = w.grain_tab
        w.tabs.setCurrentWidget(t)
        SimulatedStream(t, card())
        t.btn_prefix_custom.click()
        t.le_population.setText("临时群体")
        t.le_prefix.setText("P1")
        self.assertTrue(w.set_appearance("classic"))
        self.assertTrue(t.btn_prefix_custom.isChecked())
        self.assertEqual(t.le_population.text(), "临时群体")
        self.assertEqual(t.le_prefix.text(), "P1")
        QTest.keyClick(t.le_prefix, Qt.Key.Key_Return)
        wf = t.spike_panel.workflow
        self.assertTrue(wf.active)
        self.assertEqual(wf.prefix, "P1")
        self.assertIn("自定义材料", t.lbl_planting_info.text())
        self.shoot(t, 1)
        self.assertTrue((t._save_dir / "P1_Rep1.png").exists())
        dialog = RepDialog(t)
        self.assertIn("仅用于本机", dialog.scope.text())
        dialog.deleteLater()
        set_reps(t, 2)
        self.assertEqual(wf.total, 2)
        self.assertFalse(w.reporter.outbox.pending())
        self.assertTrue(w.set_appearance("dark"))
        self.assertTrue(t.btn_prefix_custom.isChecked())
        self.assertEqual(t.material_name.text(), "P1")
        self.assertIn("临时群体", t.lbl_planting_info.text())
        self.assertEqual(t.spike_panel.workflow.session_id, wf.session_id)
        self.shoot(t, 2)
        self.assertTrue(pump(lambda: not wf.active, 6))
        self.assertEqual(t.le_population.text(), "临时群体")
        self.assertEqual(t.le_prefix.text(), "")
        self.assertFalse(w.reporter.outbox.pending())
        t.btn_prefix_manual.click()
        self.assertTrue(t.le_population.isHidden())
        self.assertFalse(t.gallery.entries)
        self.assertIsNone(t.auto.last_manual)
        self.assertEqual(t.reps, 3)
        self.assertFalse(t._sync_rep_target)
        self.assertEqual(self.settings.value(key("grain", custom=True)), 2)
        t.le_prefix.setText("P1")
        t.spike_panel.btn_start.click()
        self.assertTrue(wf.active)
        self.assertIsNone(t._custom_info)
        self.assertEqual(t._qr_info.code, "P1")
        self.assertEqual(wf.saved_count, 0)
        self.assertEqual(wf.total, 3)
        self.shoot(t, 1)
        self.assertEqual(len(w.reporter.outbox.pending()), 1)
        self.reset(t)
        t.btn_prefix_custom.click()
        self.assertEqual(t.reps, 2)
        self.assertEqual(t.le_prefix.text(), "")

    def test_folder_or_binding_removed_after_start_never_saves_to_a_new_location(self):
        w = self.register()
        t = w.wheat_tab
        SimulatedStream(t, card())
        self.enter(t)
        folder = t._save_dir
        moved = folder.with_name("已移动")
        folder.rename(moved)
        t.snap()
        self.assertTrue(pump(lambda: not t._pending() and not t._snap_in_flight, 10))
        self.assertFalse(folder.exists())
        self.assertEqual(t.spike_panel.workflow.saved_count, 0)
        moved.rename(folder)
        index = folder / ".capture-rows.json"
        previous = index.read_bytes()
        index.unlink()
        t.snap()
        self.assertTrue(pump(lambda: not t._pending() and not t._snap_in_flight, 10))
        self.assertFalse(index.exists())
        self.assertFalse(list(folder.glob("*.png")))
        self.assertEqual(t.spike_panel.workflow.saved_count, 0)
        index.write_bytes(previous)
        self.shoot(t, 1)
        self.assertFalse(w.reporter.outbox.pending())

    def test_bad_inputs_cancelled_folder_and_expired_authorization_prevent_capture(self):
        w = self.open_window()
        t = w.wheat_tab
        t.view.show_warning = Mock()
        t.btn_prefix_custom.click()
        t.le_population.setText("F2")
        t.le_prefix.setText("A")
        t.spike_panel.btn_start.click()
        self.assertIn("登记", t.view.show_warning.call_args.args[0])
        self.assertFalse(t.spike_panel.workflow.active)
        t.set_registration({"id": 12, "display_name": "林示例"})
        stream = SimulatedStream(t, card())
        for group, name in [("", "A"), ("群体", ""), ("坏/目录", "A"), ("群体", "../A")]:
            t.le_population.setText(group)
            t.le_prefix.setText(name)
            t.spike_panel.btn_start.click()
            self.assertFalse(t.spike_panel.workflow.active)
            self.assertFalse(t.btn_snap.isEnabled())
            self.assertFalse(t._save_dir.exists())
        t.le_prefix.setText("A")
        t._save_dir = t._save_root = None
        with patch("ui.capture_widget.QFileDialog.getExistingDirectory", return_value=""):
            t.spike_panel.btn_start.click()
        self.assertFalse(t.spike_panel.workflow.active)
        self.assertTrue(t.le_prefix.isEnabled())
        self.assertIsNone(t.capture_info)
        with patch("ui.capture_widget.QFileDialog.getExistingDirectory", return_value=str(self.root / "new")):
            t.spike_panel.btn_start.click()
        self.assertTrue(t.spike_panel.workflow.active)
        self.lab.now += 91 * 86400
        t.snap()
        self.assertIn("到期", t.view.show_warning.call_args.args[0])
        self.assertFalse(stream.shutters)
        self.assertFalse(w.reporter.outbox.pending())
