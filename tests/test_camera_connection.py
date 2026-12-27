"""Exercise the real camera wrapper with ctypes SDK structures and a fake native library."""
from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from contextlib import nullcontext
from ctypes import POINTER, Structure, c_uint, c_ubyte, pointer
from pathlib import Path
from unittest.mock import Mock, patch

# 在临时替换 SDK 模块前加载二进制依赖，避免恢复 sys.modules 时卸载 NumPy。
from core import acquisition_metadata, mvs_loader  # noqa: F401


def load_camera_wrapper(missing=False):
    """Tiny non-ABI test doubles, deliberately independent of all SDK files."""
    class USB(Structure):
        _fields_ = [(key, c_ubyte * 32) for key in ("chModelName", "chSerialNumber", "chManufacturerName")]

    class Details(Structure):
        _fields_ = [("stUsb3VInfo", USB)]

    class Device(Structure):
        _fields_ = [("nTLayerType", c_uint), ("SpecialInfo", Details)]

    class Devices(Structure):
        _fields_ = [("nDeviceNum", c_uint), ("pDeviceInfo", POINTER(Device) * 4)]

    class IntValue(Structure):
        _fields_ = [("nCurValue", c_uint)]

    shim = types.ModuleType("MvCameraControl_class")
    shim.MvCamera = Mock()
    shim.MV_CC_DEVICE_INFO, shim.MV_CC_DEVICE_INFO_LIST = Device, Devices
    shim.MVCC_INTVALUE_EX = IntValue
    for name in ("MV_FRAME_OUT", "MV_SAVE_IMAGE_TO_FILE_PARAM_EX", "MVCC_FLOATVALUE", "MVCC_ENUMVALUE"):
        setattr(shim, name, Mock())
    for i, name in enumerate(("MV_ACCESS_Exclusive", "MV_GIGE_DEVICE", "MV_USB_DEVICE", "MV_GENTL_GIGE_DEVICE",
                              "MV_GENTL_CAMERALINK_DEVICE", "MV_GENTL_CXP_DEVICE", "MV_GENTL_XOF_DEVICE",
                              "MV_TRIGGER_MODE_OFF", "MV_Image_Png", "MV_Image_Jpeg", "MV_Image_Bmp", "MV_Image_Tif")):
        setattr(shim, name, 1 << i)
    for i, name in enumerate(("BayerBG8", "BayerRG8", "BayerGB8", "BayerGR8", "Mono8", "RGB8_Packed",
                              "BGR8_Packed", "YUV422_Packed", "YUV422_YUYV_Packed")):
        setattr(shim, "PixelType_Gvsp_" + name, i)
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("core._connection_test_camera", root / "core" / "camera.py")
    module = importlib.util.module_from_spec(spec)
    stubs = {name: shim for name in ("MvCameraControl_class", "CameraParams_header",
                                      "CameraParams_const", "PixelType_header")}
    # 在两个平台都执行 Windows 厂商示例接口契约，Mac 原生接口另有独立测试。
    with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {spec.name: module, **stubs}), patch(
            "core.mvs_loader.installed_mvs", return_value=nullcontext(),
            side_effect=ImportError("missing test SDK") if missing else None):
        spec.loader.exec_module(module)
    return module


class CameraRuntimeTests(unittest.TestCase):
    def test_missing_sdk_allows_non_camera_tasks_and_clean_shutdown(self):
        module = load_camera_wrapper(missing=True)
        camera = module.HikCamera()
        self.assertFalse(camera.is_connected())
        self.assertIsNone(camera.device)
        with self.assertRaisesRegex(module.CameraError, "missing test SDK"):
            camera.enumerate()
        with self.assertRaisesRegex(module.CameraError, "missing test SDK"):
            camera.connect(0)
        camera.disconnect()
        module.finalize_sdk()

    def test_initialize_failure_is_not_a_ready_device(self):
        module = load_camera_wrapper()
        module.MvCamera.MV_CC_Initialize.return_value = 1234
        with self.assertRaises(module.CameraError):
            module.HikCamera.enumerate()
        module.MvCamera.MV_CC_EnumDevices.assert_not_called()
        module.finalize_sdk()
        module.MvCamera.MV_CC_Finalize.assert_not_called()


camera_module = load_camera_wrapper()


class CameraConnectionTests(unittest.TestCase):
    def setUp(self):
        self.native_class = self.enterContext(patch.object(camera_module, "MvCamera"))
        self.native = self.native_class.return_value
        self.native.MV_CC_CreateHandle.return_value = 0
        self.native.MV_CC_OpenDevice.return_value = 0
        self.native.MV_CC_SetEnumValue.return_value = 0
        self.native.MV_CC_GetIntValueEx.return_value = 0
        self.enterContext(patch.object(camera_module, "init_sdk"))
        self.count = 1
        self.info = camera_module.MV_CC_DEVICE_INFO()
        self.info.nTLayerType = camera_module.MV_USB_DEVICE
        serial = b"opened-camera"
        for i, value in enumerate(serial):
            self.info.SpecialInfo.stUsb3VInfo.chSerialNumber[i] = value
        self.native_class.MV_CC_EnumDevices.side_effect = self.enumerate
        self.camera = camera_module.HikCamera()

    def enumerate(self, _transport, result):
        result.nDeviceNum = self.count
        for i in range(self.count):
            result.pDeviceInfo[i] = pointer(self.info)
        return 0

    def test_auto_connect_rechecks_count_before_opening(self):
        for count in (0, 2):
            with self.subTest(count=count):
                self.count = count
                with self.assertRaises(camera_module.CameraError) as caught:
                    self.camera.connect(0, single_device_only=True)
                self.assertEqual(caught.exception.device_count, count)
                self.native.MV_CC_CreateHandle.assert_not_called()
                self.native.MV_CC_OpenDevice.assert_not_called()

    def test_connected_summary_comes_from_opened_device_without_reenumerating(self):
        summary = self.camera.connect(0, single_device_only=True)
        self.assertEqual(summary.serial, "opened-camera")
        self.assertIs(self.camera.device, summary)
        self.native_class.MV_CC_EnumDevices.assert_called_once()
        self.native.MV_CC_OpenDevice.assert_called_once()

    def test_manual_connection_can_select_among_multiple_devices(self):
        self.count = 2
        summary = self.camera.connect(1)
        self.assertEqual(summary.index, 1)
        self.native.MV_CC_OpenDevice.assert_called_once()

    def test_failed_open_destroys_handle_and_allows_retry(self):
        self.native.MV_CC_OpenDevice.return_value = 0x80000301
        with self.assertRaises(camera_module.CameraError):
            self.camera.connect(0, single_device_only=True)
        self.native.MV_CC_DestroyHandle.assert_called_once()
        self.assertIsNone(self.camera._cam)
        self.native.MV_CC_OpenDevice.return_value = 0
        self.camera.connect(0, single_device_only=True)
        self.assertIs(self.camera._cam, self.native)


if __name__ == "__main__":
    unittest.main()
