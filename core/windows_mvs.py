"""Windows 安装记录。只读海康的固定键，不枚举其他软件或执行注册表命令。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_UNINSTALL = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\HIK_MVS"
_APP_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\MVS.exe"
_PREFERENCES = r"Software\Wheat\RGB_Capture"
_DIRECTORIES = "MvsDirectories"


def local_path(value):
    if not isinstance(value, str) or "\0" in value:
        return None
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    path = Path(value)
    if (not path.is_absolute() or ".." in path.parts or '"' in value or ":" in value[len(path.drive):]
            or value.replace("/", "\\").startswith("\\\\")):
        return None
    return path


def _install_root(field, value):
    if not isinstance(value, str):
        return None
    if field in ("InstallLocation", "InstallPath", "InstallDir"):
        return local_path(value)
    # NSIS 的卸载路径可能不带引号且含空格。只取指定的文件名，忽略参数和图标索引。
    name = "uninstall" if field == "UninstallString" else "MVS"
    match = re.fullmatch(
        rf'\s*("?)([^"]*?[\\/]{name}\.exe)\1(?:\s+.*|,\s*-?\d+)?\s*', value, re.IGNORECASE)
    exe = local_path(match[2]) if match else None
    if exe is None:
        return None
    parent = exe.parent
    if (parent.name.lower() in ("win32", "win64")
            and parent.parent.name.lower() == "applications"):
        return parent.parent.parent
    return parent


def _read_record(reg, hive, view, key, fields):
    try:
        with reg.OpenKey(hive, key, 0, reg.KEY_QUERY_VALUE | view) as handle:
            for field in fields:
                try:
                    value, kind = reg.QueryValueEx(handle, field)
                    if kind == reg.REG_EXPAND_SZ:
                        value = reg.ExpandEnvironmentStrings(value)
                    elif kind != reg.REG_SZ:
                        continue
                except OSError:
                    continue
                if root := _install_root(field, value):
                    yield root
    except OSError:
        return


def registered_roots():
    if sys.platform != "win32":
        return
    import winreg

    # 64 位拍照软件也要读取 32 位安装器写入的视图。
    fields = ("InstallLocation", "InstallPath", "InstallDir", "UninstallString", "DisplayIcon")
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            yield from _read_record(winreg, hive, view, _UNINSTALL, fields)
            yield from _read_record(winreg, hive, view, _APP_PATH, ("",))


def saved_directories():
    """只使用当前用户在拍照软件内确认的两项路径，失效时仍可自动查找。"""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PREFERENCES) as handle:
                paths, kind = winreg.QueryValueEx(handle, _DIRECTORIES)
                if kind == winreg.REG_MULTI_SZ and len(paths) == 2:
                    return local_path(paths[0]), local_path(paths[1])
        except OSError:
            pass
    return None, None


def save_directories(bindings, runtime):
    """在当前用户的应用偏好中一次保存两项，不改动厂商记录或环境变量。"""
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _PREFERENCES, 0, winreg.KEY_SET_VALUE) as handle:
        winreg.SetValueEx(handle, _DIRECTORIES, 0, winreg.REG_MULTI_SZ, [str(bindings), str(runtime)])


def clear_directories():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PREFERENCES, 0, winreg.KEY_SET_VALUE) as handle:
            winreg.DeleteValue(handle, _DIRECTORIES)
    except FileNotFoundError:
        pass
