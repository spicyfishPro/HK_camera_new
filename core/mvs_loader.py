"""从本机的 MVS 开发套件加载 Python 接口与 64 位相机驱动。

仅检查安装路径和用户显式配置的绝对路径。不要从工作目录、照片盘或下载包
中猜测 Python 模块与 DLL 的位置。软件无需安装 MVS 即可进行设备授权。
"""
from __future__ import annotations

import ctypes
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from . import windows_mvs

_REQUIRED = (
    "MvCameraControl_class", "CameraParams_const", "CameraParams_header",
    "MvErrorDefine_const", "PixelType_header",
)
_BINDINGS = tuple(f"{name}.py" for name in _REQUIRED)
_DLL = "MvCameraControl.dll"
_SAMPLE = Path("Samples") / "Python" / "MvImport"
_RUNTIME = Path("Runtime") / "Win64_x64"
_dll_handle = _dll_directory = None


def _absolute(value):
    path = Path(str(value).strip().strip('"')) if value else None
    return path if path and path.is_absolute() else None


def _install_bases(env):
    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if base := _absolute(env.get(key)):
            yield base
    if sys.platform == "win32":
        yield Path(r"C:\Program Files")
        yield Path(r"C:\Program Files (x86)")


def _sdk_roots(env):
    for key in ("MVCAM_SDK_PATH", "MVCAM_SDK", "MVCAM_DEVELOPMENT"):
        if sdk := _absolute(env.get(key)):
            yield sdk
    yield from windows_mvs.registered_roots()


def _samples(root):
    yield root / "Development" / _SAMPLE
    yield root / _SAMPLE


def _runtimes(root):
    yield root / _RUNTIME
    if root.name.casefold() == "development":
        yield root.parent / _RUNTIME
    # 有些电脑只把 MVS 移到另一个盘的 Program Files，系统变量仍指向 C 盘。
    if root.name.casefold() == "mvs" and root.parent.name.casefold() in (
            "program files", "program files (x86)"):
        yield root.parent / "Common Files" / "MVS" / _RUNTIME


def _binding_paths(env, preferred):
    if env.get("RGB_CAPTURE_MVIMPORT"):
        if explicit := _absolute(env["RGB_CAPTURE_MVIMPORT"]):
            yield explicit
        return
    if preferred:
        yield preferred
    for root in _sdk_roots(env):
        yield from _samples(root)
    for base in _install_bases(env):
        yield from _samples(base / "MVS")


def _runtime_paths(env, preferred):
    if env.get("RGB_CAPTURE_MVS_RUNTIME"):
        if explicit := _absolute(env["RGB_CAPTURE_MVS_RUNTIME"]):
            yield explicit
        return
    if preferred:
        yield preferred
    if root := _absolute(env.get("MVCAM_COMMON_RUNENV")):
        yield root / _RUNTIME
        yield root / "Win64_x64"
        yield root
    for root in _sdk_roots(env):
        yield from _runtimes(root)
    for key in ("CommonProgramW6432", "CommonProgramFiles", "CommonProgramFiles(x86)"):
        if common := _absolute(env.get(key)):
            yield common / "MVS" / _RUNTIME
    for base in _install_bases(env):
        yield base / "Common Files" / "MVS" / _RUNTIME
        yield base / "MVS" / _RUNTIME


def _find(paths, files):
    seen = set()
    for path in paths:
        if not path.is_absolute() or path in seen:
            continue
        seen.add(path)
        try:
            if all((path / name).is_file() for name in files):
                return path.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            # 残留安装项、不可访问的目录或失效链接不能挡住下一处有效安装。
            continue
    return None


def selected_directories(value):
    """仅检查用户所选目录及其已知子目录，不导入模块、不加载 DLL。"""
    root = windows_mvs.local_path(value)
    if not root:
        return None, None
    bindings = _find((*_samples(root), root), _BINDINGS)
    # 32 位组件也有同名 DLL，避免在手工选择时把它存为 64 位运行库。
    runtime = None
    if root.name.casefold() not in ("win32", "win32_i86", "win32_x86"):
        runtime = _find((root / _RUNTIME, root / "Win64_x64", root), (_DLL,))
    return bindings, runtime


def binding_path(env, preferred=None):
    path = _find(_binding_paths(env, preferred), _BINDINGS)
    if path:
        return path
    if env.get("RGB_CAPTURE_MVIMPORT"):
        raise ImportError("请更正或清除 RGB_CAPTURE_MVIMPORT，须指向完整的 MvImport 目录")
    raise ImportError("未找到 MVS 开发套件的 Python 接口，请安装含 Samples/Python/MvImport 的 MVS SDK")


def runtime_path(env, preferred=None):
    path = _find(_runtime_paths(env, preferred), (_DLL,))
    if path:
        return path
    if env.get("RGB_CAPTURE_MVS_RUNTIME"):
        raise ImportError("请更正或清除 RGB_CAPTURE_MVS_RUNTIME，须指向含 MvCameraControl.dll 的 64 位目录")
    raise ImportError("未找到 MVS 64 位运行库，请安装 MVS Runtime 和相机驱动")


def _register_runtime(preferred=None):
    global _dll_directory, _dll_handle
    if sys.platform == "win32" and _dll_handle is None:
        runtime = runtime_path(os.environ, preferred)
        # 保留注册句柄以支持后续按需加载。提前按绝对路径打开厂商 DLL。
        directory = os.add_dll_directory(str(runtime))
        try:
            _dll_handle = ctypes.WinDLL(str(runtime / _DLL))
        except OSError:
            directory.close()
            raise
        _dll_directory = directory


@contextmanager
def installed_mvs():
    bindings, runtime = windows_mvs.saved_directories()
    directory = binding_path(os.environ, bindings)
    _register_runtime(runtime)
    # 厂商示例互相以顶层模块的方式导入。只在载入期间临时调整搜索路径。
    for name in _REQUIRED:
        if name in sys.modules:
            file = getattr(sys.modules[name], "__file__", None)
            if not file or Path(file).resolve() != (directory / (name + ".py")).resolve():
                raise ImportError(f"MVS 模块 {name} 来源不一致，请检查开发套件并重新启动")
    sys.path.insert(0, str(directory))
    try:
        yield
    finally:
        sys.path.remove(str(directory))
