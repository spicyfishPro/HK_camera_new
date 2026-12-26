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

_REQUIRED = (
    "MvCameraControl_class", "CameraParams_const", "CameraParams_header",
    "MvErrorDefine_const", "PixelType_header",
)
_DLL = "MvCameraControl.dll"
_dll_handle = _dll_directory = None


def _absolute(value):
    path = Path(value) if value else None
    return path if path and path.is_absolute() else None


def _install_bases(env):
    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if base := _absolute(env.get(key)):
            yield base
    if sys.platform == "win32":
        yield Path(r"C:\Program Files")
        yield Path(r"C:\Program Files (x86)")


def _binding_paths(env):
    if env.get("RGB_CAPTURE_MVIMPORT"):
        if explicit := _absolute(env["RGB_CAPTURE_MVIMPORT"]):
            yield explicit
        return
    sample = Path("Samples") / "Python" / "MvImport"
    for key in ("MVCAM_SDK_PATH", "MVCAM_SDK", "MVCAM_DEVELOPMENT"):
        if sdk := _absolute(env.get(key)):
            yield sdk / sample
            yield sdk / "Development" / sample
    for base in _install_bases(env):
        yield base / "MVS" / "Development" / sample
        yield base / "MVS" / sample


def _runtime_paths(env):
    if env.get("RGB_CAPTURE_MVS_RUNTIME"):
        if explicit := _absolute(env["RGB_CAPTURE_MVS_RUNTIME"]):
            yield explicit
        return
    if root := _absolute(env.get("MVCAM_COMMON_RUNENV")):
        yield root / "Runtime" / "Win64_x64"
        yield root / "Win64_x64"
        yield root
    for key in ("CommonProgramW6432", "CommonProgramFiles", "CommonProgramFiles(x86)"):
        if common := _absolute(env.get(key)):
            yield common / "MVS" / "Runtime" / "Win64_x64"
    for base in _install_bases(env):
        yield base / "Common Files" / "MVS" / "Runtime" / "Win64_x64"


def binding_path(env):
    for path in dict.fromkeys(_binding_paths(env)):
        if all((path / f"{name}.py").is_file() for name in _REQUIRED):
            return path.resolve()
    raise ImportError("未找到 MVS 开发套件的 Python 接口，请安装含 Samples/Python/MvImport 的 MVS SDK")


def runtime_path(env):
    for path in dict.fromkeys(_runtime_paths(env)):
        if (path / _DLL).is_file():
            return path.resolve()
    raise ImportError("未找到 MVS 64 位运行库，请安装 MVS Runtime 和相机驱动")


def _register_runtime():
    global _dll_directory, _dll_handle
    if sys.platform == "win32" and _dll_handle is None:
        runtime = runtime_path(os.environ)
        # 保留注册句柄以支持后续按需加载。提前按绝对路径打开厂商 DLL。
        _dll_directory = os.add_dll_directory(str(runtime))
        _dll_handle = ctypes.WinDLL(str(runtime / _DLL))


@contextmanager
def installed_mvs():
    directory = binding_path(os.environ)
    _register_runtime()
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
