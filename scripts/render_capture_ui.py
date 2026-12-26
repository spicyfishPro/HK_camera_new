"""在无相机环境渲染 Windows/Qt 界面验收图，仅使用明确标记的测试图像。"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
# Windows 的 offscreen 插件不加载原生字体数据库，不能用于文字布局验收。
if sys.platform == "win32":
    os.environ["QT_QPA_PLATFORM"] = "windows"
else:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from test_qr_ui import QApplication, _FakeScorer  # noqa: E402
from device_fixtures import LabDevice  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from core.progress_sync import SyncService  # noqa: E402
from capture_fixtures import tag_info, tag_payload, write_tag_database
from test_acquisition_metadata import sample_metadata  # noqa: E402
from core.capture_pipeline import CaptureEvent  # noqa: E402
from core.spike_workflow import StepStatus  # noqa: E402
from ui.style import build_dark_palette, DARK_QSS  # noqa: E402
from PyQt6.QtWidgets import QScrollArea  # noqa: E402


def settle(app):
    for _ in range(15):
        app.processEvents()
        time.sleep(0.01)


def render(output: Path):
    output.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setPalette(build_dark_palette())
    app.setStyleSheet(DARK_QSS)
    render_offline(app, output)
    with tempfile.TemporaryDirectory(prefix="capture-ui-") as directory:
        folder = Path(directory)
        lab = LabDevice()
        lab.handler = lambda *_: (200, {"matches": [{"id": 1, "display_name": "张三"}]})
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()), \
                patch("ui.main_window.ROOT_USER", folder):
            window = MainWindow(reporter=SyncService(folder / "queue", start=False, device=lab.client))
        window._cancel_auto_connect()
        window.tag_source.registration.name.setText("张三")
        window.tag_source.registration.submit()
        settle(app)
        tab = window.wheat_tab
        tab.camera.is_connected = lambda: True
        tab._save_dir = Path(directory)
        tab.lbl_save_dir.setText(directory)
        tab._qr_info = tag_info(number="RIL245", row="668", group="ND3097×LX987", name="界面验证材料")
        tab._active_field_tag_code = "P1"
        tab.le_prefix.setText("P1")
        tab.sp_planting_year.setValue(2026)
        tab.cb_planting_location.setEditText('鸡泽')
        tab.lbl_planting_info.setText("2026 · 鸡泽 · ND3097×LX987\n当前编号 RIL245 · 界面验证材料\n第 668 行 · 挂牌 P1")
        wf = tab.spike_panel.workflow
        wf.start("RIL245_行668", 5)
        tab.spike_panel._rebuild_grid()
        tab._sync_gallery_context()
        tab.lbl_model.setText("设备型号：界面验证用模拟相机")
        frame = np.full((800, 1000, 3), 30, np.uint8)
        cv2.putText(
            frame,
            "LIVE PREVIEW (TEST)",
            (150, 390),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.3,
            (180, 190, 180),
            2,
        )
        for n, state in enumerate(
            ["saved", "saved", "saved", "saving", "queued", "failed"]
        ):
            rep = n // 2 + 1
            side = "front" if n % 2 == 0 else "side"
            image = np.full((320, 320, 3), 25, np.uint8)
            cv2.putText(
                image,
                f"Rep {rep}",
                (60, 145),
                cv2.FONT_HERSHEY_SIMPLEX,
                1.2,
                (50 + n * 15, 180, 210),
                2,
            )
            cv2.putText(
                image, side, (65, 205), cv2.FONT_HERSHEY_SIMPLEX, 1, (180, 180, 180), 2
            )
            path = Path(directory) / f"RIL245_行668_Rep{rep}_{side}.png"
            cv2.imencode(".png", image)[1].tofile(str(path))
            meta = replace(
                sample_metadata(),
                capture_id=str(n),
                accession_no="RIL245",
                filename_prefix="RIL245_行668",
                planting=tab._qr_info.snapshot(),
                rep=rep,
                side=side,
                filename=path.name,
            )
            event = CaptureEvent(
                str(n),
                tab._owner,
                wf.session_id,
                1,
                meta,
                path,
                None,
                state,
                score=41 + n,
                thumbnail=image,
                message="模拟磁盘满" if state == "failed" else "",
            )
            tab.gallery.update_event(event)
            wf.steps()[n].status = {
                "saved": StepStatus.PASSED,
                "failed": StepStatus.SAVE_FAILED,
            }.get(state, StepStatus.SAVING)
        wf.jump_to(4, "front")
        tab.spike_panel._refresh()
        tab.gallery.locate_current()
        scale = os.environ.get("QT_SCALE_FACTOR", "1")
        for width, height in ((1000, 600), (1366, 768), (1600, 900)):
            window.resize(width, height)
            window.show()
            tab._capture_splitter.setSizes([height - 255, 190])
            settle(app)
            tab._show_preview_frame(frame)
            tab.view.fit_to_window()
            tab.gallery.list.horizontalScrollBar().setValue(0)
            settle(app)
            for area in tab.findChildren(QScrollArea):
                if area.widget().width() > area.viewport().width():
                    raise RuntimeError("控制栏被内容撑宽，请检查路径标签和系统字体")
            target = output / f"capture-{width}x{height}-scale{scale}.png"
            if not window.grab().save(str(target)):
                raise RuntimeError(f"无法输出截图: {target}")
            print(target)
        tab.gallery.viewer.open_entry(tab.gallery.model.entries[3])
        settle(app)
        window.wheat_tab.gallery.viewer.grab().save(
            str(output / f"viewer-scale{scale}.png")
        )
        window.close()
        settle(app)


def render_offline(app, output):
    """演示两个页签共用的本地库选择，使用临时虚构挂牌及拍摄人。"""
    with tempfile.TemporaryDirectory(prefix="offline-ui-") as directory:
        folder = Path(directory)
        write_tag_database(
            folder / "field-tags-20261225.sqlite3",
            tag_payload(code="P123", row="006", number="RIL245", name="界面验证材料"),
            tag_payload(entry=2, code="P124", row="007", number="RIL246", name="下一份测试材料"),
            people=((12, "测试拍摄人"),),
        )
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()), \
                patch("ui.main_window.ROOT_USER", folder):
            window = MainWindow(reporter=SyncService(folder / 'queue', start=False, device=LabDevice().client))
        try:
            window.resize(1000, 600)
            window.show()
            window._cancel_auto_connect()
            settle(app)
            source = window.tag_source
            source.source.setCurrentIndex(1)
            source.registration.name.setText('测试拍摄人')
            source.registration.submit()
            tab = window.wheat_tab
            tab._save_root = tab._save_dir = folder / "photos"
            tab._append_capture_log = Mock()
            tab.cb_rotate.setCurrentIndex(tab.cb_rotate.findData(0))
            tab.btn_prefix_qr.click()
            qr = cv2.QRCodeEncoder_create().encode("P123")
            frame = np.full((800, 1000, 3), 255, np.uint8)
            frame[150:650, 250:750] = cv2.cvtColor(
                cv2.resize(qr, (500, 500), interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR
            )
            cv2.putText(frame, "TEST", (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (70, 70, 70), 2)
            from qr_frames import feed
            from test_capture_ui import pump
            feed(tab, frame)
            pump(lambda: tab.spike_panel.workflow.active)
            if not tab.spike_panel.workflow.active:
                raise RuntimeError("离线扫码未启动")
            for width, height in ((1000, 600), (1366, 768)):
                feed(tab, frame, count=1)
                window.resize(width, height)
                window._cancel_auto_connect()
                settle(app)
                tab.view.fit_to_window()
                if (window.tabs.tabBar().geometry().intersects(source.geometry())
                        or source.width() < source.minimumSizeHint().width()):
                    raise RuntimeError("挂牌查询栏与采集页签重叠或裁切")
                scale = os.environ.get("QT_SCALE_FACTOR", "1")
                target = output / f"offline-{width}x{height}-scale{scale}.png"
                if not window.grab().save(str(target)):
                    raise RuntimeError(f"无法输出截图: {target}")
            from PyQt6.QtCore import QTimer
            from qr_frames import card

            def snap_state(name):
                settle(app)
                tab.view.fit_to_window()
                if not window.grab().save(str(output / f"auto-{name}-scale{scale}.png")):
                    raise RuntimeError("采集状态截图失败")

            if not tab.btn_snap.isEnabled():
                raise RuntimeError("检测到有效挂牌后抓拍没有就绪")
            tab.btn_snap.click()
            assert pump(lambda: not tab._pending())
            feed(tab, frame, 1)
            snap_state("locked")
            next_frame = card("P124", width=1000, height=800)
            cv2.putText(next_frame, "TEST - P124", (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (70, 70, 70), 2)
            feed(tab, next_frame)
            assert pump(lambda: tab.auto._operation == "switch")
            window.resize(1000, 600)
            snap_state("conflict-small")
            window.resize(1366, 768)
            feed(tab, next_frame, 1)
            snap_state("conflict")
            tab.banner.cancel.click()
            feed(tab, frame)
            assert pump(lambda: tab.btn_snap.isEnabled())
            for _ in range(9):
                feed(tab, frame, 1)
                tab.btn_snap.click()
                assert pump(lambda: not tab._pending())
            assert tab.spike_panel.workflow.is_complete()
            feed(tab, frame, 1)
            snap_state("complete")
            saved = []

            def choose():
                dialog = app.activeModalWidget()
                if dialog:
                    try:
                        dialog.boxes[2, "side"].click()
                        dialog.boxes[4, "front"].click()
                        app.processEvents()
                        saved.append(dialog.grab().save(str(output / f"auto-picker-scale{scale}.png")))
                    finally:
                        dialog.reject()

            QTimer.singleShot(100, choose)
            tab.banner.action.click()
            assert saved == [True]
        finally:
            window.wheat_tab._stream = None
            window.close()
            settle(app)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    render(parser.parse_args().output)
