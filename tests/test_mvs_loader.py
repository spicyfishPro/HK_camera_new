"""验证外置相机组件的发现与隔离，不需要安装 MVS。"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core import mvs_loader


class MvsLoaderTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.sdk = self.folder / "MVS" / "Development"
        self.bindings = self.sdk / "Samples" / "Python" / "MvImport"
        self.bindings.mkdir(parents=True)
        for module in mvs_loader._REQUIRED:
            (self.bindings / f"{module}.py").write_text("testing = 42\n")
        self.runtime = self.folder / "Common Files" / "MVS" / "Runtime" / "Win64_x64"
        self.runtime.mkdir(parents=True)
        (self.runtime / "MvCameraControl.dll").touch()

    def test_default_sdk_and_runtime_paths(self):
        for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            env = {key: str(self.folder)}
            self.assertEqual(mvs_loader.binding_path(env), self.bindings)
            self.assertEqual(mvs_loader.runtime_path(env), self.runtime)
        self.assertEqual(mvs_loader.binding_path({"MVCAM_SDK_PATH": str(self.sdk)}), self.bindings)
        self.assertEqual(mvs_loader.runtime_path({"MVCAM_COMMON_RUNENV": str(self.runtime.parent)}), self.runtime)

    def test_never_guess_incomplete_or_relative_paths(self):
        for path in ("MvImport", ".", "Samples/Python/MvImport"):
            with self.assertRaises(ImportError):
                mvs_loader.binding_path({"RGB_CAPTURE_MVIMPORT": path})
        with self.assertRaises(ImportError):
            mvs_loader.runtime_path({"RGB_CAPTURE_MVS_RUNTIME": "."})
        (self.bindings / "PixelType_header.py").unlink()
        with self.assertRaises(ImportError):
            mvs_loader.binding_path({"RGB_CAPTURE_MVIMPORT": str(self.bindings)})

    def test_explicit_installation_and_temporary_import_path(self):
        self.assertEqual(mvs_loader.runtime_path({"RGB_CAPTURE_MVS_RUNTIME": str(self.runtime)}), self.runtime)
        original = sys.path[:]
        with patch.dict(os.environ, RGB_CAPTURE_MVIMPORT=str(self.bindings)), \
             patch.object(mvs_loader, "_register_runtime"), patch.dict(sys.modules):
            with mvs_loader.installed_mvs():
                import MvCameraControl_class
                self.assertEqual(MvCameraControl_class.testing, 42)
            self.assertEqual(sys.path, original)
            with patch.dict(sys.modules, {"CameraParams_header": object()}):
                with self.assertRaises(ImportError), mvs_loader.installed_mvs():
                    self.fail("混合了不同来源的绑定")
            self.assertEqual(sys.path, original)
