"""Windows 安装发现及本机偏好。测试目录与注册表键独立于真实安装。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
import uuid
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from core import mvs_loader as loader
from core import windows_mvs as windows


class InstallRecordTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve() / "海康 机器视觉"
        self.bindings = self.folder / "Development" / "Samples" / "Python" / "MvImport"
        self.runtime = self.folder / "Runtime" / "Win64_x64"
        self.bindings.mkdir(parents=True)
        self.runtime.mkdir(parents=True)
        for name in loader._REQUIRED:
            (self.bindings / f"{name}.py").write_text("test_module = True\n")
        (self.runtime / "MvCameraControl.dll").touch()

    def test_win32_installer_in_64_bit_application(self):
        reg = Mock(HKEY_LOCAL_MACHINE=1, HKEY_CURRENT_USER=2, KEY_QUERY_VALUE=1,
                   KEY_WOW64_64KEY=256, KEY_WOW64_32KEY=512, REG_SZ=1, REG_EXPAND_SZ=2)
        key = object()

        def open_key(hive, name, reserved=0, access=0):
            if hive == reg.HKEY_LOCAL_MACHINE and name == windows._UNINSTALL:
                if access == reg.KEY_WOW64_32KEY | reg.KEY_QUERY_VALUE:
                    return nullcontext(key)
                raise PermissionError
            raise FileNotFoundError

        def read(handle, field):
            self.assertIs(handle, key)
            if field == "InstallLocation":
                return 111, 4
            if field == "UninstallString":
                return '"%SDK%/uninstall.exe" /S', reg.REG_EXPAND_SZ
            raise FileNotFoundError

        reg.OpenKey.side_effect = open_key
        reg.QueryValueEx.side_effect = read
        reg.ExpandEnvironmentStrings.side_effect = lambda s: s.replace("%SDK%", str(self.folder))
        original = sys.path[:]
        with (patch.dict(sys.modules, {"winreg": reg}), patch.object(sys, "platform", "win32"),
              patch.dict(os.environ, {}, clear=True), patch.object(loader, "_dll_handle", None),
              patch.object(loader, "_dll_directory", None),
              patch.object(os, "add_dll_directory", create=True) as add,
              patch.object(loader.ctypes, "WinDLL", create=True) as load):
            for name in loader._REQUIRED:
                sys.modules.pop(name, None)
            with loader.installed_mvs():
                import MvCameraControl_class as shim
                self.assertTrue(shim.test_module)
                self.assertEqual(Path(shim.__file__).parent, self.bindings)
            self.assertEqual(sys.path, original)
            add.assert_called_once_with(str(self.runtime))
            load.assert_called_once_with(str(self.runtime / "MvCameraControl.dll"))
            self.assertIs(loader._dll_directory, add.return_value)
            self.assertIs(loader._dll_handle, load.return_value)
            self.assertEqual(dict(os.environ), {})
            reg.SetValueEx.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "需要原生 Windows 注册表")
    def test_native_registry_and_saved_directories(self):
        import _ctypes
        import winreg

        key = "Software\\RGB-Capture-test-" + uuid.uuid4().hex
        hive = winreg.HKEY_CURRENT_USER
        with winreg.CreateKey(hive, key) as handle:
            self.addCleanup(winreg.DeleteKey, hive, key)
            winreg.SetValueEx(handle, "UninstallString", 0, winreg.REG_SZ,
                              f'"{self.folder}\\uninstall.exe" /S')
        with (patch.object(windows, "_UNINSTALL", key), patch.object(windows, "_APP_PATH", key),
              patch.object(windows, "_PREFERENCES", key)):
            self.assertEqual(loader.binding_path({}), self.bindings)
            self.assertEqual(loader.runtime_path({}), self.runtime)
            # 用当前 Python 的同架构扩展充当测试 DLL。子进程退出后再清理文件。
            # 先按绝对路径装载，模拟示例代码随后按文件名获取同一个句柄。
            shutil.copyfile(_ctypes.__file__, self.runtime / "MvCameraControl.dll")
            probe = """
import ctypes, sys
from pathlib import Path
from core import mvs_loader, windows_mvs
windows_mvs._UNINSTALL = windows_mvs._APP_PATH = windows_mvs._PREFERENCES = sys.argv[1]
with mvs_loader.installed_mvs():
    import MvCameraControl_class as module
    assert module.test_module and Path(module.__file__).parent == Path(sys.argv[2])
    dll = ctypes.WinDLL('MvCameraControl.dll', winmode=0)
    assert dll._handle == mvs_loader._dll_handle._handle
    assert Path(mvs_loader._dll_handle._name).parent == Path(sys.argv[3])
"""
            env = {k: v for k, v in os.environ.items() if not k.startswith(("MVCAM_", "RGB_CAPTURE_"))}
            subprocess.run([sys.executable, "-c", probe, key, str(self.bindings), str(self.runtime)],
                           env=env, cwd=Path(loader.__file__).parents[1], check=True, timeout=30)
            self.assertEqual(windows.saved_directories(), (None, None))
            windows.save_directories(self.bindings, self.runtime)
            self.assertEqual(windows.saved_directories(), (self.bindings, self.runtime))
            with patch.object(windows, "registered_roots", side_effect=AssertionError):
                sdk, runtime = windows.saved_directories()
                self.assertEqual(loader.binding_path({}, sdk), self.bindings)
                self.assertEqual(loader.runtime_path({}, runtime), self.runtime)
            windows.clear_directories()
            self.assertEqual(windows.saved_directories(), (None, None))
            self.assertEqual(loader.binding_path({}), self.bindings)

    def test_non_windows_never_reads_registry(self):
        with patch.object(sys, "platform", "darwin"), patch.dict(sys.modules, {"winreg": None}):
            self.assertEqual(tuple(windows.registered_roots()), ())
            self.assertEqual(windows.saved_directories(), (None, None))
