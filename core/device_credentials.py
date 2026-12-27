"""按系统选择 DPAPI 或登录钥匙串，采集目录和应用包不保存设备私钥。"""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path


def system_vault():
    if sys.platform == "darwin":
        from .mac_system import MacVault
        return MacVault()
    return WindowsVault()


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    @classmethod
    def wrap(cls, data):
        return cls(len(data), (ctypes.c_ubyte * len(data)).from_buffer_copy(data))


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        r"SOFTWARE\Microsoft\Cryptography",
        0,
        winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
    ) as key:
        guid, _ = winreg.QueryValueEx(key, "MachineGuid")
    if not guid:
        raise OSError("无法确认本机")
    # DPAPI defaults to the current user. Extra local entropy also binds roaming profiles.
    entropy = _Blob.wrap(("RGB Capture v1:" + guid).encode("utf-8"))
    src, dst = _Blob.wrap(data), _Blob()
    ptr = ctypes.POINTER(_Blob)
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    convert = api.CryptProtectData if protect else api.CryptUnprotectData
    convert.argtypes = [
        ptr,
        ctypes.c_void_p,
        ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ptr,
    ]
    convert.restype = wintypes.BOOL
    release = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_void_p
    if not convert(
        ctypes.byref(src), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(dst)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(dst.data, 0, dst.size)
        release(dst.data)


class WindowsVault:
    def __init__(self):
        base = os.environ.get("LOCALAPPDATA")
        self.path = (
            Path(base) / "Wheat" / "RGB_Capture" / "device-v1.dat"
            if (os.name == "nt" and base and Path(base).is_absolute())
            else None
        )

    def read(self):
        if not self.path:
            raise OSError("设备保护需要 Windows 当前用户环境")
        try:
            with self.path.open("rb") as f:
                blob = f.read(32769)
        except FileNotFoundError:
            return None
        if not 0 < len(blob) <= 32768:
            raise ValueError
        return _dpapi(blob, protect=False)

    def save(self, data: bytes, *, first=False):
        if not self.path:
            raise OSError
        blob = _dpapi(data, protect=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix="device-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            # On Windows rename fails if a concurrent first-time enrollment won.
            if first:
                os.rename(tmp, self.path)
            else:
                os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)
