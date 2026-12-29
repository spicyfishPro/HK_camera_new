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

from PyQt6.QtCore import QSettings, QTimer  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from core.paths import ROOT_USER  # noqa: E402
from core.update_install import acknowledge_startup, discard_download  # noqa: E402

from core.logger import setup_logging  # noqa: E402
from core.camera import CameraError, init_sdk, finalize_sdk  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402


def main() -> int:
    if sys.platform == "darwin" and sys.argv[1:] == ["--self-test"]:
        from ui.mac_self_test import run
        return run()
    setup_logging()
    camera_problem = ""
    try:
        init_sdk()
    except CameraError as exc:
        camera_problem = str(exc)
        logging.getLogger(__name__).warning("相机暂不可用，仍可办理设备授权：%s", exc)

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    win = MainWindow(settings=QSettings("Wheat", "RGB_Capture"),
                     windows_mvs_problem=camera_problem if sys.platform == "win32" else "")
    win.show()
    if camera_problem:
        win._cancel_auto_connect()
        if sys.platform == "win32":
            win.set_right_status("MVS 不可用，仍可办理设备授权")
        else:
            component = "MVS 5.0 Mac 版" if sys.platform == "darwin" else "MVS 开发套件"
            win.set_right_status(f"相机组件不可用，请安装 {component} 并重启，仍可办理设备授权")
        win.statusBar().setToolTip(camera_problem)
    def confirm_start():
        stage = acknowledge_startup(ROOT_USER, sys.argv[1:])
        if stage is None:
            return
        win.updates.button.setToolTip("本次更新已安装，设备认证和采集数据保留在原处")

        def cleanup(tries=0):
            if (stage / "done").is_file():
                discard_download(stage)
            if stage.is_dir() and tries < 30:
                QTimer.singleShot(1000, lambda: cleanup(tries + 1))
        QTimer.singleShot(1500, cleanup)

    if sys.platform == "win32" and getattr(sys, "frozen", False):
        QTimer.singleShot(0, confirm_start)
    try:
        code = app.exec()
    finally:
        finalize_sdk()
    pending = win.updates.install
    if pending is not None and code == 0:
        try:
            pending.start()
        except Exception as exc:
            discard_download(pending.stage)
            QMessageBox.warning(None, "更新未启动", f"原程序已保留。请重新打开后重试。\n{exc}")
    return code


if __name__ == "__main__":
    sys.exit(main())
