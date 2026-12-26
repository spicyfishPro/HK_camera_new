"""HK Camera 图像采集软件 — 入口。

启动:
    python main.py
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

# 把项目根目录加进 sys.path,让 `from core...` / `from ui...` 跑得通
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from PyQt6.QtWidgets import QApplication  # noqa: E402

from core.logger import setup_logging  # noqa: E402
from core.camera import CameraError, init_sdk, finalize_sdk  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.style import DARK_QSS, build_dark_palette  # noqa: E402


def main() -> int:
    setup_logging()
    camera_problem = ""
    try:
        init_sdk()
    except CameraError as exc:
        camera_problem = str(exc)
        logging.getLogger(__name__).warning("相机暂不可用，仍可办理设备授权：%s", exc)

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setPalette(build_dark_palette())
    app.setStyleSheet(DARK_QSS)

    win = MainWindow()
    win.show()
    if camera_problem:
        win._cancel_auto_connect()
        win.set_right_status("未加载相机组件 · 请按安装说明安装 MVS 开发套件并重启，仍可办理设备授权")
        win.statusBar().setToolTip(camera_problem)
    try:
        return app.exec()
    finally:
        finalize_sdk()


if __name__ == "__main__":
    sys.exit(main())
