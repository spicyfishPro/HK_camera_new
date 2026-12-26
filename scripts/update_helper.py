"""独立 Windows 更新器。仅由 RGB Capture 在确认安全退出时调用。"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

from core.update_install import run_after_exit


def main():
    if len(sys.argv) != 5 or not getattr(sys, "frozen", False) or sys.platform != "win32":
        return 2
    try:
        _, pid, version, digest, signature = sys.argv
        run_after_exit(Path(sys.executable).resolve().parent, int(pid),
                       version, digest, bytes.fromhex(signature))
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(
            None, f"未能完成更新。{exc}\n\n请关闭其他采集窗口，检查磁盘空间和写入权限，再试一次。",
            "RGB Capture 更新", 0x10)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
