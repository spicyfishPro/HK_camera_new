"""macOS 钥匙串与 IOKit 电源请求。仅在实际调用时加载系统框架。"""
from __future__ import annotations

import ctypes as c
import hashlib
import logging
from contextlib import ExitStack
from functools import lru_cache

log = logging.getLogger(__name__)
_Ref = c.c_void_p
_NOT_FOUND = -25300  # errSecItemNotFound


def _library(name):
    return c.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")


def _signature(fn, result, *args):
    fn.restype, fn.argtypes = result, list(args)


@lru_cache(maxsize=1)
def _core():
    cf = _library("CoreFoundation")
    _signature(cf.CFRelease, None, _Ref)
    _signature(cf.CFStringCreateWithCString, _Ref, _Ref, c.c_char_p, c.c_uint32)
    _signature(cf.CFDataCreate, _Ref, _Ref, c.c_char_p, c.c_long)
    _signature(cf.CFDataGetLength, c.c_long, _Ref)
    _signature(cf.CFDataGetBytePtr, _Ref, _Ref)
    _signature(cf.CFDictionaryCreate, _Ref, _Ref, c.POINTER(_Ref), c.POINTER(_Ref),
               c.c_long, _Ref, _Ref)
    return cf


def _owned(stack, ref):
    if not ref:
        raise OSError("macOS 返回了空对象")
    stack.callback(_core().CFRelease, ref)
    return ref


def _string(stack, text):
    return _owned(stack, _core().CFStringCreateWithCString(None, text.encode(), 0x08000100))


@lru_cache(maxsize=1)
def _security():
    api = _library("Security")
    _signature(api.SecItemCopyMatching, c.c_int32, _Ref, c.POINTER(_Ref))
    _signature(api.SecItemAdd, c.c_int32, _Ref, c.POINTER(_Ref))
    _signature(api.SecItemUpdate, c.c_int32, _Ref, _Ref)
    return api


def _attributes(stack, **fields):
    # 键为系统常量。值和字典都由同一个栈持有，先释放字典再释放其内容。
    keys, values = [], []
    for key, value in fields.items():
        keys.append(_Ref.in_dll(_security(), key).value)
        if isinstance(value, str):
            value = _string(stack, value)
        elif isinstance(value, bytes):
            value = _owned(stack, _core().CFDataCreate(None, value, len(value)))
        values.append(value)
    refs = _Ref * len(keys)
    return _owned(stack, _core().CFDictionaryCreate(
        None, refs(*keys), refs(*values), len(keys), None, None))


def _identity(service):
    from PyQt6.QtCore import QSysInfo

    machine = bytes(QSysInfo.machineUniqueId())
    if not machine:
        raise OSError("无法识别本机，请检查系统设置")
    # 用本机标识的摘要区分迁移来的登录钥匙串。标识和摘要都不发送给服务器。
    return {
        "kSecClass": _Ref.in_dll(_security(), "kSecClassGenericPassword").value,
        "kSecAttrService": service,
        "kSecAttrAccount": hashlib.sha256(b"RGB Capture v1:" + machine).hexdigest(),
    }


def _check(status):
    if status:
        raise OSError(f"macOS 钥匙串访问失败（{status}）")


class MacVault:
    """当前用户的本机登录钥匙串。首次写入只允许新增，拒绝时不回退到明文。"""

    def __init__(self, service="com.spicyfishpro.rgb-capture.device.v1"):
        self.service = service

    def read(self):
        with ExitStack() as stack:
            query = _attributes(stack, **_identity(self.service),
                                kSecReturnData=_Ref.in_dll(_core(), "kCFBooleanTrue").value)
            result = _Ref()
            status = _security().SecItemCopyMatching(query, c.byref(result))
            if status == _NOT_FOUND:
                return None
            _check(status)
            data = _owned(stack, result.value)
            length = _core().CFDataGetLength(data)
            if not 0 < length <= 32768:
                raise ValueError("设备凭据大小异常")
            return c.string_at(_core().CFDataGetBytePtr(data), length)

    def save(self, data: bytes, *, first=False):
        if not 0 < len(data) <= 32768:
            raise ValueError("设备凭据大小异常")
        with ExitStack() as stack:
            identity = _identity(self.service)
            if first:
                item = _attributes(stack, **identity, kSecValueData=data)
                _check(_security().SecItemAdd(item, None))
            else:
                query = _attributes(stack, **identity)
                changes = _attributes(stack, kSecValueData=data)
                _check(_security().SecItemUpdate(query, changes))


@lru_cache(maxsize=1)
def _iokit():
    api = _library("IOKit")
    _signature(api.IOPMAssertionCreateWithName, c.c_int32, _Ref, c.c_uint32, _Ref, c.POINTER(c.c_uint32))
    _signature(api.IOPMAssertionRelease, c.c_int32, c.c_uint32)
    return api


def _release(assertion_id):
    if _iokit().IOPMAssertionRelease(assertion_id):
        log.warning("未能撤销 macOS 电源请求 %s", assertion_id)


def request_power(cleanup: ExitStack) -> bool:
    """每次取流独立持有请求。即使另一项申请失败，仍会在停止时释放已取得的 ID。"""
    complete = True
    for kind in ("PreventUserIdleSystemSleep", "PreventUserIdleDisplaySleep"):
        try:
            with ExitStack() as stack:
                name = _string(stack, "RGB Capture streaming")
                assertion_id = c.c_uint32()
                status = _iokit().IOPMAssertionCreateWithName(
                    _string(stack, kind), 255, name, c.byref(assertion_id))
                if status:
                    raise OSError(f"IOKit 返回 {status}")
                cleanup.callback(_release, assertion_id.value)
        except (OSError, AttributeError, c.ArgumentError):
            log.warning("无法申请 macOS 电源请求 %s", kind, exc_info=True)
            complete = False
    return complete
