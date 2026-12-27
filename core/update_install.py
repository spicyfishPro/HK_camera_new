"""Windows 应用退出后的替换与回退。所有操作限定在同盘的三个程序项内。"""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .update_delta import DELTA, DELTA_SIG, verify_delta
from .update_package import (
    EXE, HELPER, INSTALL, INTERNAL, UpdateError, check_installed, is_link, verify_package,
)

ARCHIVE = "release.zip"
BACKUP = "previous"
PAYLOAD = "payload"


def new_stage(root: Path) -> Path:
    path = root / (".rgb-update-" + uuid.uuid4().hex)
    path.mkdir(mode=0o700)
    return path


def check_stage(stage: Path) -> None:
    if (not re.fullmatch(r"\.rgb-update-[a-f0-9]{32}", stage.name)
            or not stage.is_dir() or is_link(stage)):
        raise UpdateError("更新工作目录无效")


def discard_download(stage: Path) -> None:
    """只清理已知的临时文件。在用的更新器和意外出现的任何其他文件都会留下。"""
    try:
        check_stage(stage)
        for name in (ARCHIVE, DELTA, DELTA_SIG, HELPER, "ready", "done"):
            (stage / name).unlink(missing_ok=True)
        stage.rmdir()
    except (OSError, UpdateError):
        pass


def _spawn(args: list[str], cwd: Path) -> subprocess.Popen:
    # 从 PyInstaller 启动另一个独立程序时使用全新的运行环境。
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    return subprocess.Popen(args, cwd=cwd, env=env, close_fds=True, shell=False)


def start_updater(stage: Path, version: str, digest: str, signature: bytes):
    check_stage(stage)
    if (sys.platform != "win32" or not getattr(sys, "frozen", False)
            or Path(sys.executable).resolve() != stage.parent / EXE):
        raise UpdateError("仅支持完整解压的 Windows 正式版")
    helper = stage / HELPER
    if helper.exists() or is_link(helper):
        raise UpdateError("更新工作目录已被占用")
    shutil.copyfile(stage.parent / INTERNAL / HELPER, helper)
    return _spawn([str(helper), str(os.getpid()), version, digest, signature.hex()], stage)


def wait_for_exit(pid: int) -> None:
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    if pid <= 0 or pid == os.getpid():
        raise UpdateError("无法识别需要等待的进程")
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if ctypes.get_last_error() == 87:  # 已退出的 PID
            return
        raise UpdateError("无法确认采集软件已退出，请稍后重试")
    try:
        if kernel.WaitForSingleObject(handle, 90000) != 0:
            raise UpdateError("采集软件仍在运行，未替换任何程序文件")
    finally:
        kernel.CloseHandle(handle)


def _move(source: Path, dest: Path):
    # 某些杀毒软件会在进程退出后短暂占用 EXE。
    for attempt in range(16):
        try:
            os.replace(source, dest)
            return
        except PermissionError:
            if attempt == 15:
                raise
            time.sleep(.15)


class RecoveryRequired(UpdateError):
    """暂时不能恢复或重启。不得删除备份，也不能在新进程未退出时回退。"""


def launch_and_wait(root: Path, stage: Path) -> None:
    child = _spawn([str(root / EXE), "--updated", stage.name], root)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if (stage / "ready").is_file():
            return
        if child.poll() is not None:
            raise UpdateError("新版启动异常")
        time.sleep(.2)
    raise RecoveryRequired(f"新版仍在启动，已保留原程序备份。请检查程序窗口和 {stage / BACKUP}")


def replace_program(stage: Path, version: str, digest: str, signature: bytes) -> None:
    """只移动经过清单核对的程序项。先取走旧 EXE，最后放入新 EXE。"""
    check_stage(stage)
    root = stage.parent
    payload, previous = stage / PAYLOAD, stage / BACKUP
    if any(p.exists() or is_link(p) for p in (previous, payload, stage / "ready", stage / "done")):
        raise UpdateError("更新工作目录已使用")
    delta, proof = stage / DELTA, stage / DELTA_SIG
    base = None
    if delta.exists() or proof.exists():
        if ((stage / ARCHIVE).exists() or is_link(proof) or not proof.is_file()
                or proof.stat().st_size != 64 or not delta.is_file()):
            raise UpdateError("增量安装文件不完整或存在冲突")
        base = check_installed(root, version)
        verify_delta(delta, root, base, version, digest, signature, proof.read_bytes(), extract=payload)
    else:
        verify_package(stage / ARCHIVE, version, digest, signature, extract=payload)
    # 还原期间也可能有其他进程更改原目录，移动前重新核对。
    current = check_installed(root, version)
    if base is not None and base != current:
        raise UpdateError("还原期间原程序已变化，请重新检查更新")
    previous.mkdir(mode=0o700)
    performed = []
    try:
        for source, dest in ((root, previous), (payload, root)):
            order = (EXE, INSTALL, INTERNAL) if source == root else (INTERNAL, INSTALL, EXE)
            for name in order:
                if (dest / name).exists() or is_link(dest / name):
                    raise UpdateError("程序文件被占用")
                _move(source / name, dest / name)
                performed.append((dest / name, source / name))
        launch_and_wait(root, stage)
    except RecoveryRequired:
        raise
    except Exception as exc:
        try:
            for source, dest in reversed(performed):
                _move(source, dest)
        except OSError as restore_error:
            raise RecoveryRequired(f"程序文件被占用，请关闭所有采集程序并从 {previous} 恢复原程序") from restore_error
        raise UpdateError(f"已回退至原程序。{exc}") from exc
    # 到达主窗口，且旧程序清单已逐一校验。清理失败也不能触发回退。
    try:
        shutil.rmtree(previous)
        payload.rmdir()
    except OSError:
        pass


def run_after_exit(stage: Path, pid: int, version: str, digest: str, signature: bytes):
    check_stage(stage)
    wait_for_exit(pid)
    try:
        replace_program(stage, version, digest, signature)
    except RecoveryRequired:
        raise
    except Exception:
        # 只有确认原程序完整或回退成功后才重新启动旧版。
        if (stage.parent / EXE).is_file():
            _spawn([str(stage.parent / EXE)], stage.parent)
        raise
    finally:
        for name in (ARCHIVE, DELTA, DELTA_SIG):
            try:
                (stage / name).unlink(missing_ok=True)
            except OSError:
                pass
    (stage / "done").touch(exist_ok=False)


def acknowledge_startup(root: Path, args: list[str]) -> Path | None:
    if len(args) == 2 and args[0] == "--updated":
        try:
            if Path(args[1]).name != args[1]:
                return None
            stage = root / args[1]
            check_stage(stage)
            if not (stage / BACKUP / EXE).is_file():
                return None
            (stage / "ready").touch(exist_ok=False)
            return stage
        except (UpdateError, OSError):
            pass
    return None
