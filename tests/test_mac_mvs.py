"""Mac 相机接口回归。仅使用合成像素和测试时编译的 C 库，无需安装厂商 SDK。"""
from __future__ import annotations

import ctypes as c
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

# 在模拟 macOS 平台之前加载相机模块的共用依赖。
from core import acquisition_metadata, mvs_loader  # noqa: F401
from core import mac_mvs as m


def load_mac_camera():
    # 其他 UI 测试用内存相机替换 core.camera，在独立模块名下加载实际采集代码。
    spec = importlib.util.spec_from_file_location("core._mac_camera_test", Path(m.__file__).with_name("camera.py"))
    camera = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {spec.name: camera}), patch.object(sys, "platform", "darwin"):
        spec.loader.exec_module(camera)
    return camera


camera = load_mac_camera()


class MacCameraTests(unittest.TestCase):
    def test_native_layout(self):
        for struct, size in ((m.MV_CC_DEVICE_INFO, 636), (m.MV_CC_DEVICE_INFO_LIST, 2056),
                             (m.MV_FRAME_OUT, 336), (m._FrameInfo, 264),
                             (m.MVCC_FLOATVALUE, 28), (m.MVCC_ENUMVALUE, 280),
                             (m.MVCC_INTVALUE_EX, 96)):
            self.assertEqual(c.sizeof(struct), size, struct.__name__)
        self.assertEqual(m._FrameInfo.enPixelType.offset, 8)
        self.assertEqual(m._FrameInfo.nFrameLenEx.offset, 128)

    def test_missing_framework_and_load_error_do_not_access_fallback_paths(self):
        m._framework.cache_clear()
        with (tempfile.TemporaryDirectory() as temp,
              patch.object(m, "FRAMEWORK", Path(temp) / "test"),
              patch.object(c, "CDLL", side_effect=OSError("wrong architecture")) as loader):
            with self.assertRaisesRegex(camera.CameraError, "MVS 5.0"):
                camera.HikCamera.enumerate()
            loader.assert_not_called()
            m.FRAMEWORK.touch()
            with self.assertRaisesRegex(camera.CameraError, "不兼容"):
                camera.HikCamera().connect(0)
            loader.assert_called_once_with(str(m.FRAMEWORK))
            camera.finalize_sdk()

    def convert(self, data, pixel):
        frame = m.MV_FRAME_OUT()
        info = frame.stFrameInfo
        frame.pBufAddr = data.ctypes.data
        info.nHeight, info.nWidth = data.shape[:2]
        info.nFrameLen = data.nbytes
        info.enPixelType = pixel
        converted = camera.HikCamera()._frame_to_bgr(frame)
        # 模拟 SDK 归还后立即复用缓冲，预览和照片必须保有独立像素。
        data.fill(0)
        return converted

    def test_channel_order_for_all_bayer_patterns(self):
        for kind in ("RGGB", "BGGR", "GBRG", "GRBG"):
            with self.subTest(kind=kind):
                tile = np.array([{"R": 201, "G": 90, "B": 9}[letter] for letter in kind], np.uint8).reshape(2, 2)
                frame = np.tile(tile, (4, 4))
                converted = self.convert(frame, getattr(m, "PixelType_Gvsp_Bayer" + kind[:2] + "8"))
                np.testing.assert_array_equal(converted, np.full((8, 8, 3), [9, 90, 201], np.uint8))

    def test_packed_rgb_bgr_mono_and_yuv(self):
        expected = np.full((2, 4, 3), [65, 88, 173], np.uint8)
        for data, pixel in ((expected.copy(), m.PixelType_Gvsp_BGR8_Packed),
                            (expected[:, :, ::-1].copy(), m.PixelType_Gvsp_RGB8_Packed)):
            np.testing.assert_array_equal(self.convert(data, pixel), expected)
        mono = np.full((2, 4), 128, np.uint8)
        np.testing.assert_array_equal(self.convert(mono, m.PixelType_Gvsp_Mono8), np.full_like(expected, 128))
        for pair, pixel in (([128, 235], m.PixelType_Gvsp_YUV422_Packed),
                            ([235, 128], m.PixelType_Gvsp_YUV422_YUYV_Packed)):
            frame = np.full((2, 4, 2), pair, np.uint8)
            np.testing.assert_array_equal(self.convert(frame, pixel), np.full_like(expected, 255))

    def test_rejects_truncated_and_unsupported_images_before_read(self):
        for shape, pixel in (((2, 2), m.PixelType_Gvsp_RGB8_Packed), ((2, 3, 2), m.PixelType_Gvsp_YUV422_Packed),
                             ((2, 2), 0x01100003)):
            with self.subTest(pixel=pixel), self.assertRaises(camera.CameraError):
                self.convert(np.zeros(shape, np.uint8), pixel)


@unittest.skipUnless(sys.platform == "darwin", "需要 Mac 原生 clang 和 dyld")
class NativeCameraTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        lib = root / "SyntheticCamera.dylib"
        subprocess.run(["/usr/bin/clang", "-std=c11", "-Wall", "-Werror", "-dynamiclib",
                        "-o", lib, Path(__file__).with_name("mac_camera_stub.c")], check=True, timeout=60)
        cls.enterClassContext(patch.object(m, "FRAMEWORK", lib))
        m._framework.cache_clear()
        cls.addClassCleanup(m._framework.cache_clear)

    def setUp(self):
        self.cam = camera.HikCamera()
        self.addCleanup(camera.finalize_sdk)
        self.addCleanup(self.cam.disconnect)

    def test_enumerate_usb_gige_and_round_trip_parameters(self):
        usb, net = self.cam.enumerate()
        self.assertEqual((usb.model, usb.serial, usb.manufacturer), ("Test USB", "USB-123", "Synthetic"))
        self.assertEqual((net.model, net.serial, net.ip), ("Test GigE", "NET-456", "192.0.2.1"))
        with self.assertRaises(camera.CameraError):
            self.cam.connect(0, single_device_only=True)
        self.assertEqual(self.cam.connect(1), net)
        self.assertTrue(self.cam.is_connected())
        self.assertEqual(self.cam.get_int("GevSCPSPacketSize")[0], 8192)
        self.cam.set_int("TestInt", 2**46 + 9)
        self.assertEqual(self.cam.get_int("TestInt"), (2**46 + 9, -1, 2**63 - 1))
        self.cam.set_float("ExposureTime", 365.125)
        self.assertEqual(self.cam.get_float("ExposureTime"), (365.125, 0.5, 65000.0))
        self.cam.set_enum("Mode", 0xf0000011)
        self.assertEqual(self.cam.get_enum("Mode"), 0xf0000011)
        self.cam.set_enum_string("Mode", "Continuous")
        self.assertEqual(self.cam.get_enum("Mode"), 2)
        for enabled in (True, False):
            self.cam.set_bool("Enabled", enabled)
            self.assertIs(self.cam.get_bool("Enabled"), enabled)
        self.cam.disconnect()
        self.assertFalse(self.cam.is_connected())
        self.assertEqual(self.cam.connect(0), usb)

    def test_stream_invalid_frame_release_next_frame_save_and_shutdown(self):
        self.cam.connect(0)
        self.assertTrue(self.cam.set_latest_frame_strategy())
        self.cam.set_float("ExposureTime", 4000.5)
        self.cam.start_grabbing()
        self.assertTrue(self.cam.clear_image_buffer())
        self.assertIsNone(self.cam.grab_frame_bgr(0))
        with self.assertRaisesRegex(camera.CameraError, "数据长度"):
            self.cam.grab_frame_bgr(1)
        image, frame = self.cam.grab_frame_bgr(1000)
        try:
            metadata = self.cam.copy_frame_metadata(frame)
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "测试 麦穗.png"
                self.cam.save_frame_to_file(frame, path)
                saved = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        finally:
            self.cam.free_frame(frame)
        self.cam.disconnect()
        self.assertFalse(self.cam.is_connected())
        self.assertFalse(self.cam.is_grabbing)
        expected = np.arange(36, dtype=np.uint8).reshape((3, 4, 3))[:, :, ::-1]
        np.testing.assert_array_equal(image, expected)
        np.testing.assert_array_equal(saved, expected)
        self.assertEqual((metadata.width, metadata.height, metadata.frame_length), (4, 3, 40))
        self.assertEqual((metadata.pixel_format, metadata.frame_number), ("RGB8", 124))
        self.assertEqual((metadata.exposure_time_us, metadata.gain), (4000.5, 2.5))
        self.assertEqual((metadata.device_timestamp, metadata.host_timestamp), (3 * 2**32 + 1, 12345678901))
