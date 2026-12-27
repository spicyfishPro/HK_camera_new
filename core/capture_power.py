"""连续采集的临时电源请求。每条取流线程独立持有，不改系统电源设置。"""
from __future__ import annotations

import ctypes
import logging
import sys
from contextlib import ExitStack

log = logging.getLogger(__name__)

_DISPLAY_REQUIRED = 0
_SYSTEM_REQUIRED = 1
_SIMPLE_STRING = 1
_INVALID_HANDLE = ctypes.c_void_p(-1).value


# REASON_CONTEXT 的联合体还需容纳 Detailed，不能只分配一个字符串指针。
class _Detailed(ctypes.Structure):
    _fields_ = [("module", ctypes.c_void_p), ("resource", ctypes.c_uint32),
                ("count", ctypes.c_uint32), ("strings", ctypes.POINTER(ctypes.c_wchar_p))]


class _Reason(ctypes.Union):
    _fields_ = [("simple", ctypes.c_wchar_p), ("detailed", _Detailed)]


class _ReasonContext(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("flags", ctypes.c_uint32), ("reason", _Reason)]


def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.PowerCreateRequest.argtypes = [ctypes.POINTER(_ReasonContext)]
    api.PowerCreateRequest.restype = ctypes.c_void_p
    for fn in (api.PowerSetRequest, api.PowerClearRequest):
        fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fn.restype = ctypes.c_int
    api.CloseHandle.argtypes = [ctypes.c_void_p]
    api.CloseHandle.restype = ctypes.c_int
    return api


def _call(api, name, *args):
    """单个请求失败不影响另一个请求，也不能阻止释放句柄或继续采集。"""
    try:
        result = getattr(api, name)(*args)
        if result and result != _INVALID_HANDLE:
            return result
        log.warning("连续采集电源请求 %s 失败，Windows 错误码 %s", name, ctypes.get_last_error())
    except (OSError, ctypes.ArgumentError):
        log.warning("连续采集电源请求 %s 异常", name, exc_info=True)
    return None


def request_capture_power(cleanup: ExitStack) -> bool:
    """成功取流后调用一次。停止时可从其他线程关闭 cleanup，即使 SDK 仍在等帧。"""
    if sys.platform == "darwin":
        from .mac_system import request_power
        return request_power(cleanup)
    if sys.platform != "win32":
        return True
    try:
        api = _kernel32()
    except (AttributeError, OSError):
        log.warning("无法加载 Windows 电源接口", exc_info=True)
        return False

    context = _ReasonContext(0, _SIMPLE_STRING, _Reason(simple="RGB Capture 正在连续采集图像"))
    handle = _call(api, "PowerCreateRequest", ctypes.byref(context))
    if not handle:
        return False
    # ExitStack 逆序执行，先逐项撤销成功的请求，最后关闭本次采集的私有句柄。
    cleanup.callback(_call, api, "CloseHandle", handle)
    complete = True
    for kind in (_SYSTEM_REQUIRED, _DISPLAY_REQUIRED):
        if _call(api, "PowerSetRequest", handle, kind):
            cleanup.callback(_call, api, "PowerClearRequest", handle, kind)
        else:
            complete = False
    return complete
