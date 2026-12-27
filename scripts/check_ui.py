"""在独立进程中验证 Qt 缩放并渲染两个平台各自的原生界面。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    mac = sys.platform == "darwin"
    scales = ("1", "2") if mac else ("1", "1.25", "1.5")
    for scale in scales:
        env = dict(os.environ, QT_SCALE_FACTOR=scale)
        if scale != "1":
            for pattern in ("test_capture_ui.py", "test_device_enrollment.py"):
                subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                                "-p", pattern, "-v"], cwd=ROOT, env=env, check=True, timeout=360)
        env["QT_QPA_PLATFORM"] = "cocoa" if mac else "windows"
        subprocess.run([sys.executable, "scripts/render_capture_ui.py", "--output", "ui-validation"],
                       cwd=ROOT, env=env, check=True, timeout=300)


if __name__ == "__main__":
    main()
