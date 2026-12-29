"""验证外置相机组件的发现与隔离，不需要安装 MVS。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core import mvs_loader, windows_mvs


class MvsLoaderTests(unittest.TestCase):
    def setUp(self):
        # 即使在装有 MVS 的电脑上，也只检查测试目录。
        self.roots = self.enterContext(patch.object(windows_mvs, "registered_roots", return_value=()))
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

    def test_non_default_install_with_shared_runtime(self):
        custom = self.folder / "相机软件 5.0" / "海康应用"
        custom.parent.mkdir()
        self.sdk.parent.rename(custom)
        self.roots.return_value = (self.folder / "removed", custom)
        env = {"CommonProgramFiles(x86)": str(self.folder / "Common Files")}
        self.assertEqual(mvs_loader.binding_path(env), custom / "Development" / mvs_loader._SAMPLE)
        self.assertEqual(mvs_loader.runtime_path(env), self.runtime)

    def test_non_default_runtime_and_sdk_locations_without_env(self):
        self.roots.return_value = (self.sdk.parent, self.runtime.parent.parent)
        self.assertEqual(mvs_loader.binding_path({}), self.bindings)
        self.assertEqual(mvs_loader.runtime_path({}), self.runtime)

    def test_other_drives_program_files_and_wrong_runtime_bitness(self):
        base = self.folder / "D 模拟盘" / "Program Files (x86)"
        base.mkdir(parents=True)
        (self.folder / "Common Files").rename(base / "Common Files")
        self.roots.return_value = (base / "MVS",)
        expected = base / "Common Files" / "MVS" / "Runtime" / "Win64_x64"
        self.assertEqual(mvs_loader.runtime_path({}), expected)
        wrong = expected.parent / "Win32_i86"
        wrong.mkdir()
        (wrong / mvs_loader._DLL).touch()
        self.assertEqual(mvs_loader.selected_directories(str(wrong)), (None, None))

    def test_explicit_pins_win_and_do_not_fall_back_to_other_versions(self):
        self.roots.side_effect = AssertionError("不应读取安装记录")
        env = {"RGB_CAPTURE_MVIMPORT": f'"{self.bindings}"',
               "RGB_CAPTURE_MVS_RUNTIME": str(self.runtime)}
        self.assertEqual(mvs_loader.binding_path(env, self.folder / "stale"), self.bindings)
        self.assertEqual(mvs_loader.runtime_path(env, self.folder / "stale"), self.runtime)
        with self.assertRaisesRegex(ImportError, "RGB_CAPTURE_MVIMPORT"):
            mvs_loader.binding_path({"RGB_CAPTURE_MVIMPORT": "."}, self.bindings)
        with self.assertRaisesRegex(ImportError, "RGB_CAPTURE_MVS_RUNTIME"):
            mvs_loader.runtime_path({"RGB_CAPTURE_MVS_RUNTIME": "old"}, self.runtime)

    def test_selection_only_checks_the_chosen_tree(self):
        for directory in (self.sdk.parent, self.sdk, self.bindings):
            self.assertEqual(mvs_loader.selected_directories(str(directory)), (self.bindings, None))
        for directory in (self.runtime.parent.parent, self.runtime.parent, self.runtime):
            self.assertEqual(mvs_loader.selected_directories(str(directory)), (None, self.runtime))
        for directory in (str(self.folder), "MvImport", ".", "", "../", None):
            self.assertEqual(mvs_loader.selected_directories(directory), (None, None))
        with patch.object(mvs_loader, "_install_bases", return_value=()):
            env = {"PATH": str(self.runtime), "PYTHONPATH": str(self.bindings)}
            with self.assertRaises(ImportError):
                mvs_loader.runtime_path(env)
            with self.assertRaises(ImportError):
                mvs_loader.binding_path(env)

    def test_incomplete_preference_falls_through_and_registration_is_temporary_on_failure(self):
        self.roots.return_value = (self.sdk.parent, self.runtime.parent.parent)
        missing = self.folder / "uninstalled"
        self.assertEqual(mvs_loader.binding_path({}, missing), self.bindings)
        self.assertEqual(mvs_loader.runtime_path({}, missing), self.runtime)
        with (patch.object(sys, "platform", "win32"), patch.object(mvs_loader, "_dll_handle", None),
              patch.object(mvs_loader, "_dll_directory", None),
              patch.object(os, "add_dll_directory", create=True) as add_directory,
              patch.object(mvs_loader.ctypes, "WinDLL", create=True, side_effect=OSError) as load,
              patch.dict(os.environ, {"RGB_CAPTURE_MVS_RUNTIME": str(self.runtime)}),
              self.assertRaises(OSError)):
            mvs_loader._register_runtime()
        load.assert_called_once_with(str(self.runtime / "MvCameraControl.dll"))
        add_directory.return_value.close.assert_called_once_with()

    def test_windows_install_record_paths_are_data_not_commands(self):
        with patch.object(windows_mvs, "Path", PureWindowsPath):
            for root in (r"D:\MVS", r"E:\自定义 目录\机器视觉", r"F:\Tools, SDK\MVS 5"):
                for key, value in (
                    ("InstallLocation", root + "\\"),
                    ("UninstallString", root + r"\uninstall.exe"),
                    ("UninstallString", f'"{root}\\Uninstall.exe" /S'),
                    ("DisplayIcon", f'"{root}\\Applications\\Win64\\MVS.exe",0'),
                    ("", root + r"\Applications\Win32\MVS.exe"),
                ):
                    with self.subTest(key=key, value=value):
                        self.assertEqual(windows_mvs._install_root(key, value), PureWindowsPath(root))
            for path in (r".\MVS", r"D:camera", r"\mvs", r"\\server\share\mvs", r"\\?\C:\MVS",
                         "C:\\MVS\0", r"D:\camera\..\MVS"):
                self.assertIsNone(windows_mvs._install_root("InstallLocation", path))
            for command in ("msiexec /x {001}", "uninstall.exe", r"C:\Tools\other.exe /S",
                            r'"C:\Tools\helper.exe" "D:\MVS\uninstall.exe"'):
                self.assertIsNone(windows_mvs._install_root("UninstallString", command))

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
