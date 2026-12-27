"""检查 Windows 调用约定、句柄归属和失败后的清理，不修改系统电源设置。"""
from __future__ import annotations

import ctypes
import sys
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from core import capture_power as power


class PowerRequestTests(unittest.TestCase):
    def setUp(self):
        self.cleanup = self.enterContext(ExitStack())
        self.api = Mock()
        self.handle = 0x123456789
        self.api.PowerCreateRequest.return_value = self.handle
        self.api.PowerSetRequest.return_value = 1
        self.api.PowerClearRequest.return_value = 1
        self.api.CloseHandle.return_value = 1
        self.loader = self.enterContext(patch.object(
            ctypes, "WinDLL", create=True, return_value=self.api))
        self.enterContext(patch.object(ctypes, "get_last_error", create=True, return_value=5))
        self.enterContext(patch.object(power, "sys", SimpleNamespace(platform="win32")))

    def test_request_uses_full_width_handle_and_clears_only_its_own_flags(self):
        self.assertTrue(power.request_capture_power(self.cleanup))
        self.loader.assert_called_once_with("kernel32", use_last_error=True)
        self.assertEqual(self.api.PowerCreateRequest.restype, ctypes.c_void_p)
        context = ctypes.cast(self.api.PowerCreateRequest.call_args.args[0],
                              ctypes.POINTER(power._ReasonContext)).contents
        self.assertEqual((context.version, context.flags), (0, 1))
        self.assertIn("RGB Capture", context.reason.simple)
        self.assertEqual(ctypes.sizeof(context), 32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 24)
        self.assertEqual(self.api.PowerSetRequest.call_args_list, [call(self.handle, 1), call(self.handle, 0)])
        self.api.PowerClearRequest.assert_not_called()
        self.cleanup.close()
        self.cleanup.close()
        self.assertEqual(self.api.method_calls[3:], [
            call.PowerClearRequest(self.handle, 0), call.PowerClearRequest(self.handle, 1),
            call.CloseHandle(self.handle),
        ])

    def test_missing_or_invalid_handle_never_reaches_set_or_close(self):
        with self.assertLogs(power.log, "WARNING"):
            for handle in (None, ctypes.c_void_p(-1).value):
                self.api.PowerCreateRequest.return_value = handle
                self.assertFalse(power.request_capture_power(self.cleanup))
            self.loader.side_effect = OSError("unavailable")
            self.assertFalse(power.request_capture_power(self.cleanup))
        self.cleanup.close()
        self.api.PowerSetRequest.assert_not_called()
        self.api.CloseHandle.assert_not_called()

    def test_one_rejected_request_keeps_the_other_until_stop(self):
        for outcomes, kept in [([0, 1], 0), ([1, OSError("denied")], 1)]:
            with self.subTest(kept=kept), self.assertLogs(power.log, "WARNING"):
                self.api.reset_mock()
                self.api.PowerSetRequest.side_effect = outcomes
                self.assertFalse(power.request_capture_power(self.cleanup))
                self.assertEqual(self.api.PowerSetRequest.call_count, 2)
                self.api.PowerClearRequest.assert_not_called()
                self.cleanup.close()
                self.api.PowerClearRequest.assert_called_once_with(self.handle, kept)
                self.api.CloseHandle.assert_called_once_with(self.handle)

    def test_clear_error_still_releases_second_request_and_handle(self):
        self.api.PowerClearRequest.side_effect = [OSError("denied"), 1]
        self.assertTrue(power.request_capture_power(self.cleanup))
        with self.assertLogs(power.log, "WARNING"):
            self.cleanup.close()
        self.assertEqual(self.api.PowerClearRequest.call_count, 2)
        self.api.CloseHandle.assert_called_once_with(self.handle)

    def test_non_windows_does_not_load_native_api(self):
        power.sys.platform = "darwin"
        self.assertTrue(power.request_capture_power(self.cleanup))
        self.cleanup.close()
        self.loader.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 原生电源接口")
class NativePowerTests(unittest.TestCase):
    def test_set_and_clear_both_native_requests(self):
        with self.assertNoLogs(power.log, "WARNING"), ExitStack() as cleanup:
            self.assertTrue(power.request_capture_power(cleanup))
