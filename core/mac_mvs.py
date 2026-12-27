"""macOS 的 MVS 4.7 C 接口。使用用户安装的 Framework，不执行外部 Python 示例。

只声明采集要用的 ABI。设备描述由 SDK 持有，帧和参数缓冲由调用方分配。
布局及参数以 macOS 64 位为准，见 tests/test_mac_mvs.py。
"""
from __future__ import annotations

import ctypes as c
from functools import lru_cache
from pathlib import Path

FRAMEWORK = Path("/Library/Frameworks/MvCameraControl.framework/MvCameraControl")
MV_GIGE_DEVICE = 1
MV_USB_DEVICE = 4
MV_GENTL_GIGE_DEVICE = 0x40
MV_ACCESS_Exclusive = 1
MV_TRIGGER_MODE_OFF = 0

# GenICam PFNC 标准像素格式。
PixelType_Gvsp_Mono8 = 0x01080001
PixelType_Gvsp_BayerGR8 = 0x01080008
PixelType_Gvsp_BayerRG8 = 0x01080009
PixelType_Gvsp_BayerGB8 = 0x0108000A
PixelType_Gvsp_BayerBG8 = 0x0108000B
PixelType_Gvsp_RGB8_Packed = 0x02180014
PixelType_Gvsp_BGR8_Packed = 0x02180015
PixelType_Gvsp_YUV422_Packed = 0x0210001F
PixelType_Gvsp_YUV422_YUYV_Packed = 0x02100032

_U32 = c.c_uint32
_U16 = c.c_uint16
_Handle = c.c_void_p


class _GigE(c.Structure):
    _fields_ = [
        ("_config", _U32 * 2), ("nCurrentIp", _U32), ("_network", _U32 * 2),
        ("chManufacturerName", c.c_ubyte * 32), ("chModelName", c.c_ubyte * 32),
        ("_vendor", c.c_ubyte * 80), ("chSerialNumber", c.c_ubyte * 16),
        ("_tail", _U32 * 9),
    ]


class _USB(c.Structure):
    _fields_ = [
        ("_identifiers", _U32 * 35), ("chModelName", c.c_ubyte * 64),
        ("_product", c.c_ubyte * 128), ("chManufacturerName", c.c_ubyte * 64),
        ("chSerialNumber", c.c_ubyte * 64), ("_tail", _U32 * 20),
    ]


class _Transport(c.Union):
    _fields_ = [("stGigEInfo", _GigE), ("stUsb3VInfo", _USB), ("_other", _U32 * 151)]


class MV_CC_DEVICE_INFO(c.Structure):
    _fields_ = [
        ("_header", _U32 * 3), ("nTLayerType", _U32),
        ("_reserved", _U32 * 4), ("SpecialInfo", _Transport),
    ]


class MV_CC_DEVICE_INFO_LIST(c.Structure):
    _fields_ = [("nDeviceNum", _U32), ("pDeviceInfo", c.POINTER(MV_CC_DEVICE_INFO) * 256)]


class _FrameInfo(c.Structure):
    _fields_ = [
        # macOS 的枚举同时包含 -1 和大于 INT32_MAX 的值，Clang 使用 64 位。
        ("nWidth", _U16), ("nHeight", _U16), ("enPixelType", c.c_int64),
        ("nFrameNum", _U32), ("nDevTimeStampHigh", _U32), ("nDevTimeStampLow", _U32),
        ("_pad", _U32), ("nHostTimeStamp", c.c_int64), ("nFrameLen", _U32),
        ("nSecondCount", _U32), ("nCycleCount", _U32), ("nCycleOffset", _U32),
        ("fGain", c.c_float), ("fExposureTime", c.c_float), ("nAverageBrightness", _U32),
        ("nRed", _U32), ("nGreen", _U32), ("nBlue", _U32),
        ("nFrameCounter", _U32), ("nTriggerIndex", _U32), ("_io", _U32 * 2),
        ("nOffsetX", _U16), ("nOffsetY", _U16), ("_chunk_size", _U32),
        ("nLostPacket", _U32), ("_chunk_count", _U32), ("_chunks", c.c_void_p),
        ("nExtendWidth", _U32), ("nExtendHeight", _U32), ("nFrameLenEx", c.c_uint64),
        ("_unused", c.c_uint64 * 16),
    ]


class MV_FRAME_OUT(c.Structure):
    _fields_ = [("pBufAddr", c.c_void_p), ("stFrameInfo", _FrameInfo), ("_tail", _U32 * 16)]


class MVCC_INTVALUE_EX(c.Structure):
    _fields_ = [("nCurValue", c.c_int64), ("nMax", c.c_int64), ("nMin", c.c_int64),
                ("_unused", c.c_int64 * 9)]


class MVCC_FLOATVALUE(c.Structure):
    _fields_ = [("fCurValue", c.c_float), ("fMax", c.c_float), ("fMin", c.c_float),
                ("_unused", _U32 * 4)]


class MVCC_ENUMVALUE(c.Structure):
    _fields_ = [("nCurValue", _U32), ("_unused", _U32 * 69)]


# 必须声明 argtypes，特别是 64 位句柄、浮点寄存器和 int64 节点。
def _bind(lib):
    def method(name, *args, result=_U32):
        fn = getattr(lib, "MV_CC_" + name)
        fn.argtypes = list(args)
        fn.restype = result

    for name in ("Initialize", "Finalize", "GetSDKVersion"):
        method(name)
    method("EnumDevices", _U32, c.POINTER(MV_CC_DEVICE_INFO_LIST))
    method("CreateHandle", c.POINTER(_Handle), c.POINTER(MV_CC_DEVICE_INFO))
    method("OpenDevice", _Handle, _U32, _U16)
    method("IsDeviceConnected", _Handle, result=c.c_bool)
    method("GetOptimalPacketSize", _Handle, result=c.c_int)
    for name in ("CloseDevice", "DestroyHandle", "StartGrabbing", "StopGrabbing", "ClearImageBuffer"):
        method(name, _Handle)
    # 部分版本未公开最新帧策略。相机层会回退到逐帧取流，保持采集可用。
    if hasattr(lib, "MV_CC_SetGrabStrategy"):
        method("SetGrabStrategy", _Handle, _U32)
    method("GetImageBuffer", _Handle, c.POINTER(MV_FRAME_OUT), _U32)
    method("FreeImageBuffer", _Handle, c.POINTER(MV_FRAME_OUT))
    for key, read, write in (
        ("BoolValue", c.c_bool, c.c_bool),
        ("EnumValue", MVCC_ENUMVALUE, _U32),
        ("FloatValue", MVCC_FLOATVALUE, c.c_float),
        ("IntValueEx", MVCC_INTVALUE_EX, c.c_int64),
    ):
        method("Get" + key, _Handle, c.c_char_p, c.POINTER(read))
        method("Set" + key, _Handle, c.c_char_p, write)
    method("SetEnumValueByString", _Handle, c.c_char_p, c.c_char_p)
    return lib


@lru_cache(maxsize=1)
def _framework():
    if not FRAMEWORK.is_file():
        raise OSError("未安装新版 MvCameraControl.framework，请安装海康 MVS 5.0 macOS 版")
    try:
        return _bind(c.CDLL(str(FRAMEWORK)))
    except (AttributeError, OSError) as exc:
        raise OSError(f"海康框架不兼容，请检查 MVS 版本和芯片架构（{exc}）") from exc


class MvCamera:
    """与采集层共用接口。ctypes 对 POINTER(T) 自动按引用传入 T 实例。"""

    def __init__(self):
        self.lib = _framework()
        self.handle = _Handle()

    @staticmethod
    def MV_CC_Initialize():
        return _framework().MV_CC_Initialize()

    @staticmethod
    def MV_CC_Finalize():
        return _framework().MV_CC_Finalize()

    @staticmethod
    def MV_CC_EnumDevices(mask, devices):
        return _framework().MV_CC_EnumDevices(mask, devices)

    def MV_CC_CreateHandle(self, info):
        return self.lib.MV_CC_CreateHandle(c.byref(self.handle), info)

    def MV_CC_OpenDevice(self, access, key):
        return self.lib.MV_CC_OpenDevice(self.handle, access, key)

    def MV_CC_IsDeviceConnected(self):
        return self.lib.MV_CC_IsDeviceConnected(self.handle)

    def MV_CC_CloseDevice(self):
        return self.lib.MV_CC_CloseDevice(self.handle)

    def MV_CC_DestroyHandle(self):
        return self.lib.MV_CC_DestroyHandle(self.handle)

    def MV_CC_GetOptimalPacketSize(self):
        return self.lib.MV_CC_GetOptimalPacketSize(self.handle)

    def MV_CC_StartGrabbing(self):
        return self.lib.MV_CC_StartGrabbing(self.handle)

    def MV_CC_StopGrabbing(self):
        return self.lib.MV_CC_StopGrabbing(self.handle)

    def MV_CC_SetGrabStrategy(self, strategy):
        return self.lib.MV_CC_SetGrabStrategy(self.handle, strategy)

    def MV_CC_ClearImageBuffer(self):
        return self.lib.MV_CC_ClearImageBuffer(self.handle)

    def MV_CC_GetImageBuffer(self, frame, timeout):
        return self.lib.MV_CC_GetImageBuffer(self.handle, frame, timeout)

    def MV_CC_FreeImageBuffer(self, frame):
        return self.lib.MV_CC_FreeImageBuffer(self.handle, frame)

    def MV_CC_GetIntValueEx(self, key, value):
        return self.lib.MV_CC_GetIntValueEx(self.handle, key.encode("ascii"), value)

    def MV_CC_SetIntValueEx(self, key, value):
        return self.lib.MV_CC_SetIntValueEx(self.handle, key.encode("ascii"), value)

    MV_CC_SetIntValue = MV_CC_SetIntValueEx

    def MV_CC_GetFloatValue(self, key, value):
        return self.lib.MV_CC_GetFloatValue(self.handle, key.encode("ascii"), value)

    def MV_CC_SetFloatValue(self, key, value):
        return self.lib.MV_CC_SetFloatValue(self.handle, key.encode("ascii"), value)

    def MV_CC_GetEnumValue(self, key, value):
        return self.lib.MV_CC_GetEnumValue(self.handle, key.encode("ascii"), value)

    def MV_CC_SetEnumValue(self, key, value):
        return self.lib.MV_CC_SetEnumValue(self.handle, key.encode("ascii"), value)

    def MV_CC_SetEnumValueByString(self, key, value):
        return self.lib.MV_CC_SetEnumValueByString(self.handle, key.encode("ascii"), value.encode("ascii"))

    def MV_CC_GetBoolValue(self, key, value):
        return self.lib.MV_CC_GetBoolValue(self.handle, key.encode("ascii"), value)

    def MV_CC_SetBoolValue(self, key, value):
        return self.lib.MV_CC_SetBoolValue(self.handle, key.encode("ascii"), value)
