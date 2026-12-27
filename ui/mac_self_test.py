"""在解压后的 Mac 程序内检查原生窗口、依赖和照片写入。使用隔离队列，不联网。"""
from __future__ import annotations

import math
import platform
import ssl
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtWidgets import QApplication

from core.build_info import APP_VERSION, get_build_info
from core.camera import CameraError, init_sdk
from core.field_tag_lookup import detect_field_tag_qr
from core.file_commit import commit_new_file
from core.mac_mvs import FRAMEWORK
from core.network import https_context
from core.paths import ROOT_USER
from core.progress_sync import SyncService
from core.quality import BRISQUEScorer

from .main_window import MainWindow


def run() -> int:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    # 已有 SDK 的电脑也可离线自检，绝不打开或占用相机。
    if not FRAMEWORK.exists():
        try:
            init_sdk()
        except CameraError:
            pass
        else:
            raise RuntimeError("缺少 MVS 时不应报告初始化成功")
    if getattr(sys, "frozen", False) and ROOT_USER != Path.home() / "Library/Application Support/RGB Capture":
        raise RuntimeError("运行数据目录错误")
    context = https_context()
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise RuntimeError("HTTPS 证书验证未启用")
    with tempfile.TemporaryDirectory(prefix="RGB Capture 自检 ") as temp:
        root = Path(temp)
        frame = np.random.default_rng(302).integers(0, 256, (384, 512, 3), dtype=np.uint8)
        code = "P302TEST"
        qr = cv2.QRCodeEncoder_create().encode(code)
        qr = cv2.resize(np.pad(qr, 6, constant_values=255), None, fx=8, fy=8,
                        interpolation=cv2.INTER_NEAREST)
        if detect_field_tag_qr(cv2.cvtColor(qr, cv2.COLOR_GRAY2BGR)).code != code:
            raise RuntimeError("二维码自检失败")
        staged = root / "待写入.png"
        saved = root / "试拍_行1_Rep1_front.png"
        ok, buf = cv2.imencode(".png", frame)
        if not ok:
            raise RuntimeError("无法编码照片")
        buf.tofile(str(staged))
        commit_new_file(staged, saved)
        if not np.array_equal(cv2.imdecode(np.fromfile(saved, dtype=np.uint8), cv2.IMREAD_COLOR), frame):
            raise RuntimeError("照片像素未能往返")
        score = BRISQUEScorer().score_file(saved)
        if score is None or not math.isfinite(score):
            raise RuntimeError("无法加载质检模型")
        window = MainWindow(
            reporter=SyncService(root / "queue", start=False),
            settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat),
        )
        window.show()
        window._cancel_auto_connect()
        window.updates.stop(clean_exit=True)
        checked = False

        def check_window():
            nonlocal checked
            ready = (window.isVisible() and window.tabs.count() == 2
                     and window.windowTitle() == f"RGB Capture {APP_VERSION}"
                     and get_build_info().app_version == APP_VERSION)
            checked = ready and window.close()
            if not checked:
                app.exit(1)

        QTimer.singleShot(1100, check_window)
        result = app.exec()
        if result or not checked:
            return 1
        print(f"RGB Capture {APP_VERSION} {platform.machine()} {app.platformName()} self-test OK", flush=True)
        return 0
