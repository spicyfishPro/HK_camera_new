"""未安装 MVS 或缺失记录时的 Windows 设置入口。两端均可离屏测试。"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtWidgets import QPushButton
from test_qr_ui import QApplication, SyncService, _FakeScorer

from core import mvs_loader, windows_mvs
from ui.main_window import MainWindow
from ui.mvs_setup import MvsDialog


class MvsSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.folder / "本机 MVS 5.0"
        self.bindings = self.root / "Development" / "Samples" / "Python" / "MvImport"
        self.runtime = self.folder / "另一个盘" / "Runtime" / "Win64_x64"
        self.bindings.mkdir(parents=True)
        self.runtime.mkdir(parents=True)
        for name in mvs_loader._REQUIRED:
            (self.bindings / f"{name}.py").touch()
        (self.runtime / "MvCameraControl.dll").touch()
        self.enterContext(patch.dict(os.environ, {name: "" for name in os.environ
                                                 if name.upper().startswith(("MVCAM_", "RGB_CAPTURE_", "COMMONPROGRAM"))}))
        self.enterContext(patch.object(mvs_loader, "_install_bases", return_value=()))
        self.enterContext(patch.object(windows_mvs, "registered_roots", return_value=()))
        self.saved = self.enterContext(patch.object(windows_mvs, "saved_directories", return_value=(None, None)))
        self.save = self.enterContext(patch.object(windows_mvs, "save_directories"))
        self.clear = self.enterContext(patch.object(windows_mvs, "clear_directories"))
        self.select = self.enterContext(patch("ui.mvs_setup.QFileDialog.getExistingDirectory"))

    def dialog(self):
        box = MvsDialog(None)
        self.addCleanup(box.close)
        return box

    def test_select_split_install_recheck_and_save(self):
        dialog = self.dialog()
        self.select.side_effect = ["", str(self.folder), str(self.root), str(self.runtime)]
        dialog.browse[0].click()
        self.assertFalse(dialog.save.isEnabled())
        dialog.browse[0].click()
        self.assertIn("没有完整", dialog.hint.text())
        dialog.browse[0].click()
        self.assertEqual(Path(dialog.paths[0].text()), self.bindings)
        self.assertFalse(dialog.save.isEnabled())
        dialog.browse[1].click()
        self.assertTrue(dialog.save.isEnabled())
        dll = self.runtime / "MvCameraControl.dll"
        dll.unlink()
        dialog.save.click()
        self.save.assert_not_called()
        self.assertIn("已变化", dialog.hint.text())
        dll.touch()
        dialog.save.click()
        self.save.assert_called_once_with(self.bindings, self.runtime)
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)

    def test_root_sets_both_and_write_error_does_not_confirm(self):
        self.runtime.parent.rename(self.root / "Runtime")
        dialog = self.dialog()
        self.select.return_value = str(self.root)
        dialog.browse[0].click()
        self.assertTrue(dialog.save.isEnabled())
        self.save.side_effect = PermissionError()
        dialog.save.click()
        self.assertIn("权限", dialog.hint.text())
        self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
        self.clear.assert_not_called()

    def test_reuse_shared_runtime_and_clear_old_choice(self):
        self.saved.return_value = (self.folder / "old", None)
        os.environ["MVCAM_COMMON_RUNENV"] = str(self.runtime.parent)
        dialog = self.dialog()
        self.select.return_value = str(self.root)
        dialog.browse[0].click()
        self.assertTrue(dialog.save.isEnabled())
        self.assertEqual(Path(dialog.paths[1].text()), self.runtime)
        dialog.reset.click()
        self.clear.assert_called_once_with()
        self.save.assert_not_called()

    def test_invalid_explicit_override_is_explained(self):
        os.environ["RGB_CAPTURE_MVIMPORT"] = str(self.folder / "missing")
        dialog = self.dialog()
        self.assertFalse(dialog.browse[0].isEnabled())
        self.assertIn("RGB_CAPTURE_MVIMPORT", dialog.hint.text())
        self.assertFalse(dialog.save.isEnabled())

    def test_entry_survives_layout_changes_only_after_sdk_error(self):
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()):
            window = MainWindow(reporter=SyncService(self.folder / "queue", start=False),
                                windows_mvs_problem="安装记录缺失")
        self.addCleanup(window.close)
        self.addCleanup(window.set_appearance, "light")
        window._cancel_auto_connect()
        window.resize(1000, 600)
        window.show()
        for appearance in ("light", "classic", "dark"):
            window.set_appearance(appearance)
            self.app.processEvents()
            button = window.statusBar().findChild(QPushButton, "mvsSetup")
            self.assertTrue(button.isVisible())
            self.assertEqual(button.toolTip(), "安装记录缺失")
            self.assertFalse(button.geometry().intersects(window.updates.button.geometry()))
            with patch.object(MvsDialog, "exec", return_value=1):
                button.click()
            self.assertIn("重新打开", window._right_status.text())
