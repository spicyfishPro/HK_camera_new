"""在无相机环境渲染双平台 Qt 界面验收图，仅使用明确标记的测试图像。"""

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
from ui.style import build_palette, QSS  # noqa: E402
from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtWidgets import QScrollArea  # noqa: E402


def prepare_window(window):
    # 两端的窗口管理器都可能把顶层窗口压到运行器的可用屏幕大小。保留原生字体与缩放，
    # 只让截图窗口不映射到桌面。打包后由两端各自的启停测试实际显示主窗口。
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)


def save_layout(window, target, width, height):
    pixmap = window.grab()
    actual = pixmap.deviceIndependentSize()
    # Windows 分数缩放可能带来小于 1 个逻辑像素的舍入误差。
    if (abs(actual.width() - width) >= 1 or abs(actual.height() - height) >= 1):
        raise RuntimeError(f"截图尺寸错误 {target.name}: {actual.width()} × {actual.height()}")
    if not pixmap.save(str(target)):
        raise RuntimeError(f"无法输出截图: {target}")
    print(f"{target} ({pixmap.width()} × {pixmap.height()})")


def settle(app):
    for _ in range(15):
        app.processEvents()
        time.sleep(0.01)


def check_control_width(tab):
    # Qt 在设置页第一次显示前不会完成滚动条和内容的布局。
    # 按实际操作依次进入三页，逐一检查后回到采集页。
    from PyQt6.QtWidgets import QApplication

    def check():
        for area in tab.findChildren(QScrollArea):
            if area.isVisible() and area.widget().width() > area.viewport().width():
                raise RuntimeError(f"可见控制栏被内容撑宽，{area.widget().width()} > {area.viewport().width()}")

    check()
    tab.settings_button.click()
    page = tab.param_tabs.currentIndex()
    for i in range(tab.param_tabs.count()):
        tab.param_tabs.setCurrentIndex(i)
        settle(QApplication.instance())
        assert tab.param_tabs.widget(i).isVisible()
        check()
    tab.param_tabs.setCurrentIndex(page)
    tab.settings_button.click()
    settle(QApplication.instance())
    assert tab.task_scroll.isVisible()
    check()


def render(output: Path):
    output.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setPalette(build_palette())
    app.setStyleSheet(QSS)
    if sys.platform == "win32":
        render_mvs_setup(app, output)
    render_custom(app, output)
    render_offline(app, output)
    with tempfile.TemporaryDirectory(prefix="capture-ui-") as directory:
        folder = Path(directory)
        lab = LabDevice()
        lab.handler = lambda *_: (200, {"matches": [{"id": 1, "display_name": "张三"}]})
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()), \
                patch("ui.main_window.ROOT_USER", folder):
            window = MainWindow(reporter=SyncService(folder / "queue", start=False, device=lab.client))
        prepare_window(window)
        window._cancel_auto_connect()
        window.tag_source.registration.name.setText("张三")
        window.tag_source.registration.submit()
        settle(app)
        tab = window.wheat_tab
        tab.camera.is_connected = lambda: True
        tab._save_dir = Path(directory)
        tab.lbl_save_dir.setText(directory)
        tab._show_identity(tag_info(number="RIL245", row="668", group="ND3097×LX987", name="界面验证材料"))
        tab._update_button_states()
        wf = tab.spike_panel.workflow
        wf.start("RIL245_行668", 5)
        tab.spike_panel._rebuild_grid()
        tab._update_prefix_source_controls()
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
            settle(app)
            tab._show_preview_frame(frame)
            tab.view.fit_to_window()
            tab.gallery.list.horizontalScrollBar().setValue(0)
            settle(app)
            check_control_width(tab)
            target = output / f"capture-{width}x{height}-scale{scale}.png"
            save_layout(window, target, width, height)
        tab.gallery.viewer.open_entry(tab.gallery.model.entries[3])
        settle(app)
        window.wheat_tab.gallery.viewer.grab().save(
            str(output / f"viewer-scale{scale}.png")
        )
        window.close()
        settle(app)


def render_mvs_setup(app, output):
    """缺少开发套件时的状态栏入口和分盘安装对话框，只展示模拟路径。"""
    from ui.mvs_setup import MvsDialog

    scale = os.environ.get("QT_SCALE_FACTOR", "1")
    with (tempfile.TemporaryDirectory(prefix="capture-mvs-") as directory,
          patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()),
          patch("ui.main_window.ROOT_USER", Path(directory)),
          patch("core.windows_mvs.saved_directories", return_value=(None, None)),
          patch("core.mvs_loader.binding_path", side_effect=ImportError),
          patch("core.mvs_loader.runtime_path", return_value=Path(r"C:\Program Files (x86)\Common Files\MVS\Runtime\Win64_x64")),
          patch.dict(os.environ, RGB_CAPTURE_MVIMPORT="", RGB_CAPTURE_MVS_RUNTIME="")):
        window = MainWindow(reporter=SyncService(Path(directory) / "queue", start=False, device=LabDevice().client),
                            windows_mvs_problem="未找到 MVS 开发套件")
        prepare_window(window)
        window._cancel_auto_connect()
        window.resize(1000, 600)
        window.show()
        window.set_right_status("MVS 不可用，仍可办理设备授权")
        settle(app)
        save_layout(window, output / f"mvs-entry-scale{scale}.png", 1000, 600)
        dialog = MvsDialog(window)
        prepare_window(dialog)
        dialog.show()
        settle(app)
        save_layout(dialog, output / f"mvs-setup-scale{scale}.png", dialog.width(), dialog.height())
        dialog.close()
        window.close()
        settle(app)


def render_custom(app, output):
    """核对无挂牌输入、保存和扫码断网恢复。整个过程只访问临时目录和测试设备。"""
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QMessageBox
    from qr_frames import SimulatedStream, card
    from test_capture_ui import pump

    scale = os.environ.get("QT_SCALE_FACTOR", "1")
    lab = LabDevice()
    person = {"id": 1, "display_name": "测试拍摄人"}

    def respond(action, data):
        if action == "people":
            return 200, {"matches": [person]}
        assert action == "tag"
        if lab.actions.count("tag") == 1:
            return 503, {}
        return 200, dict(tag_payload(code=data["code"]), photographer=person)

    lab.handler = respond
    with tempfile.TemporaryDirectory(prefix="capture-custom-") as directory:
        folder = Path(directory)
        with patch("ui.capture_widget.BRISQUEScorer", return_value=_FakeScorer()), \
                patch("ui.main_window.ROOT_USER", folder):
            window = MainWindow(reporter=SyncService(folder / "queue", start=False, device=lab.client))
        prepare_window(window)
        preview = QTimer(window)
        t = window.wheat_tab
        try:
            window.resize(1000, 600)
            window.show()
            window._cancel_auto_connect()
            registration = window.tag_source.registration
            registration.name.setText(person["display_name"])
            registration.submit()
            assert pump(lambda: t._person == person, 10)
            t._append_capture_log = Mock()
            t._save_root = t._save_dir = folder / "photos"
            t.lbl_save_dir.setText(str(t._save_root))
            t.cb_rotate.setCurrentIndex(t.cb_rotate.findData(0))
            frame = card()
            cv2.putText(frame, "TEST - NO TAG", (165, 280), cv2.FONT_HERSHEY_SIMPLEX,
                        2.0, (70, 70, 70), 3)
            stream = SimulatedStream(t, frame)
            t._update_button_states(streaming=True)
            t.btn_stream.setText("停止采集")
            t._show_preview_frame(frame)
            t.btn_prefix_custom.click()
            t.le_population.setText("试验群体 A")
            t.le_prefix.setText("样品-001")
            settle(app)
            check_control_width(t)
            for widget in (t.le_population, t.le_prefix, t.spike_panel.btn_start,
                           t.btn_prefix_qr, t.btn_prefix_manual, t.btn_prefix_custom):
                if not widget.isVisible() or widget.width() < widget.minimumSizeHint().width():
                    raise RuntimeError(f"自定义材料输入控件被裁切 {widget.accessibleName()}")
            save_layout(window, output / f"custom-entry-scale{scale}.png", 1000, 600)
            t.spike_panel.btn_start.click()
            assert pump(t.btn_snap.isEnabled, 10)
            t.btn_snap.click()
            assert pump(lambda: not t._pending() and t.spike_panel.workflow.saved_count == 1, 15)
            assert (t._save_dir / "样品-001_Rep1_front.png").is_file()
            assert not window.reporter.outbox.pending() and lab.actions == ["people"]
            window.resize(1366, 768)
            for theme in ("light", "dark", "classic"):
                if theme != window.appearance:
                    assert window.set_appearance(theme)
                settle(app)
                assert t.btn_prefix_custom.isChecked() and t.btn_snap.isEnabled()
                save_layout(window, output / f"custom-{theme}-scale{scale}.png", 1366, 768)
            assert window.set_appearance("light")
            with patch("PyQt6.QtWidgets.QMessageBox.question",
                       return_value=QMessageBox.StandardButton.Yes):
                t.spike_panel.btn_reset.click()
            window.resize(1000, 600)
            t.btn_prefix_qr.click()
            stream.frame = card("P123")
            preview.timeout.connect(lambda: t._show_preview_frame(stream.frame))
            preview.start(100)
            assert pump(lambda: t.auto.retrying, 15)
            settle(app)
            save_layout(window, output / f"qr-retry-scale{scale}.png", 1000, 600)
            assert pump(lambda: t.auto.matched() and t.btn_snap.isEnabled(), 15)
            assert lab.actions == ["people", "tag", "tag"] and len(stream.shutters) == 1
        finally:
            preview.stop()
            t._stream = None
            window.close()
            settle(app)


def render_offline(app, output):
    """演示两个页签共用的本地库选择，使用临时虚构挂牌及拍摄人。"""
    from PyQt6.QtCore import QTimer
    from qr_frames import SimulatedStream, card
    from test_capture_ui import pump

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
        prepare_window(window)
        preview = QTimer(window)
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
            # 离屏渲染大图和缩放可能超过一帧的有效期。和现场取流一样持续提供
            # 当前挂牌的图像，等真正的识别与写盘结果，不延长软件的判定时限。
            stream = SimulatedStream(tab, frame)
            preview.timeout.connect(lambda: tab._show_preview_frame(stream.frame))
            preview.start(100)
            tab._update_button_states(streaming=True)
            tab.btn_stream.setText("停止采集")
            workflow = tab.spike_panel.workflow

            def wait_for(code, ready):
                if not pump(lambda: tab.auto.scanner.stable == code and ready(), timeout=15):
                    raise RuntimeError(f"{code} 未就绪，{tab.banner.title.text()} {tab.banner.detail.text()}")

            def shoot(expected):
                wait_for("P123", lambda: tab.btn_snap.isEnabled() and tab.auto.allowed())
                tab.btn_snap.click()
                assert pump(lambda: not tab._pending() and workflow.saved_count == expected, timeout=15)
                assert len(stream.shutters) == expected

            wait_for("P123", lambda: workflow.active)
            for width, height in ((1000, 600), (1366, 768)):
                window.resize(width, height)
                window._cancel_auto_connect()
                settle(app)
                wait_for("P123", tab.btn_snap.isEnabled)
                tab.view.fit_to_window()
                if (window.tabs.tabBar().geometry().intersects(source.geometry())
                        or source.width() < source.minimumSizeHint().width()):
                    raise RuntimeError("挂牌查询栏与采集页签重叠或裁切")
                scale = os.environ.get("QT_SCALE_FACTOR", "1")
                target = output / f"offline-{width}x{height}-scale{scale}.png"
                save_layout(window, target, width, height)

            def snap_state(name, code, ready):
                settle(app)
                wait_for(code, ready)
                # 刚切换的提示栏需要再处理一轮布局事件，小窗口的换行高度才会生效。
                app.processEvents()
                wait_for(code, ready)
                tab.view.fit_to_window()
                if not window.grab().save(str(output / f"auto-{name}-scale{scale}.png")):
                    raise RuntimeError("采集状态截图失败")

            shoot(1)
            snap_state("locked", "P123", tab.btn_snap.isEnabled)
            next_frame = card("P124", width=1000, height=800)
            cv2.putText(next_frame, "TEST - P124", (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (70, 70, 70), 2)
            stream.frame = next_frame
            window.resize(1000, 600)
            snap_state("conflict-small", "P124", lambda: tab.auto._operation == "switch")
            window.resize(1366, 768)
            snap_state("conflict", "P124", lambda: tab.auto._operation == "switch")
            tab.banner.cancel.click()
            stream.frame = frame
            for expected in range(2, 11):
                shoot(expected)
            assert workflow.is_complete()
            snap_state("complete", "P123", lambda: tab.auto._operation == "retake")
            saved = []

            def choose():
                dialog = tab.auto._dialog
                if dialog is not None and dialog.isVisible():
                    try:
                        dialog.boxes[2, "side"].click()
                        dialog.boxes[4, "front"].click()
                        app.processEvents()
                        if dialog.isVisible() and dialog.positions() == {(2, "side"), (4, "front")}:
                            saved.append(dialog.grab().save(str(output / f"auto-picker-scale{scale}.png")))
                    finally:
                        dialog.reject()

            # 上一张截图写盘后，先等新帧确认挂牌，避免弹窗期间上一帧过期而被保护性关闭。
            after_capture = time.perf_counter()
            wait_for("P123", lambda: tab.auto.scanner._last >= after_capture
                     and tab.auto._operation == "retake" and tab.auto.allowed())
            QTimer.singleShot(100, choose)
            tab.banner.action.click()
            assert saved == [True], f"重拍选择窗口截图失败，当前挂牌 {tab.auto.scanner.stable}"
            assert len(stream.shutters) == 10 and workflow.is_complete()
        finally:
            preview.stop()
            window.wheat_tab._stream = None
            window.close()
            settle(app)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    render(parser.parse_args().output)
