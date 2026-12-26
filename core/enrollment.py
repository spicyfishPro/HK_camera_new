"""用户主动发起的设备申请。只有正常设备协议返回的有效签名授权才能启用拍摄。"""

from __future__ import annotations

import http.client
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime


class DeviceError(Exception):
    """只传递面向拍摄人的安全错误。"""

    def __init__(self, message, *, reason=""):
        super().__init__(message)
        self.reason = reason


_ACTIVE = {
    "sending": "apply",
    "pending": "poll",
    "cancelling": "cancel",
    "claiming": "claim",
}
_MESSAGES = {
    "sending": "正在提交本机申请…",
    "pending": "等待管理员审批。请把本机的 8 位核对码告知负责人，批准后自动领取。",
    "cancelling": "正在撤回，等待平台确认…",
    "claiming": "管理员已批准，正在核验并领取授权…",
    "timeout": "申请已过期。请确认管理员在线后重新申请。",
    "rejected": "管理员已拒绝申请。请联系负责人核对后再申请。",
    "cancelled": "已撤回申请。",
    "paused": "管理员已暂停接收新申请。请联系负责人，或使用离线申请。",
    "revoked": "原设备已被吊销，请联系管理员。",
    "expired": "设备授权已过期。请联系管理员续期，再点「获取或更新授权」。",
    "conflict": "已有其他待审申请或设备信息冲突。请联系管理员核对。",
    "missing": "平台未找到该申请。请先点「获取或更新授权」核对，必要时重新申请。",
}


@dataclass(frozen=True)
class EnrollmentView:
    state: str = ""
    station: str = ""
    code: str = ""
    message: str = ""
    expires: int = 0

    @property
    def active(self):
        return self.state in _ACTIVE

    @property
    def deadline(self):
        return (
            datetime.fromtimestamp(self.expires).strftime("%m-%d %H:%M")
            if self.expires
            else ""
        )


class Enrollment:
    """Network I/O runs in the existing sync worker, outside the credential lock."""

    def __init__(self, device):
        self.device = device
        self._busy = False
        self._next = 0
        self._errors = 0
        self._notice = ""

    def _current(self):
        device = self.device
        if device._error or device._state.get("revoked") or device.enrolled:
            return {}
        return device._state.get("enrollment") or {}

    def view(self):
        with self.device._lock:
            row = self._current()
            state = row.get("state", "")
            return EnrollmentView(
                state,
                row.get("station", ""),
                row.get("code", ""),
                (self._notice or _MESSAGES.get(state, "")) if state else "",
                row.get("expires", 0),
            )

    def _save(self, row, delay=0):
        if self._current() != row:
            self.device._save(enrollment=row)
        self._next = time.monotonic() + delay
        self._errors = 0
        self._notice = ""

    def start(self, station=""):
        station = station.strip()
        if not re.fullmatch(r"[A-Za-z0-9\u4e00-\u9fff ._()（）-]{0,24}", station):
            raise DeviceError(
                "设备名称限 24 字，可用中文、字母、数字、空格或 - _ . ( )。"
            )
        with self.device._lock:
            if self.device.enrolled:
                raise DeviceError("本机已登记，续期请点「获取或更新授权」。")
            if self.view().active:
                raise DeviceError("本机已有申请，请等待审批或先撤回。")
            self.device.application()  # Initialize the same protected key used for offline export.
            self._save(
                dict(
                    state="sending",
                    station=station,
                    request_id=secrets.token_hex(16),
                    started=int(self.device._clock()),
                )
            )

    def withdraw(self):
        with self.device._lock:
            row = self._current()
            if row.get("state") not in ("sending", "pending"):
                raise DeviceError("当前没有可撤回的申请。")
            self._save({**row, "state": "cancelling", "code": ""})

    def _retry(self, notice, floor=0):
        self._errors = min(self._errors + 1, 4)
        delay = max(floor, 15 * 2 ** (self._errors - 1)) + secrets.randbelow(5)
        self._next = time.monotonic() + delay
        self._notice = f"{notice} 约 {delay} 秒后自动重试。"

    def _finish(self, row, state):
        self._save({"state": state, "station": row["station"]})

    def _consume(self, row, status, result):
        """Only accept a response for this exact request. No server-supplied text in the UI."""
        if not isinstance(result, dict):
            raise ValueError
        if status != 200:
            error = result.get("error")
            if status == 429:
                self._retry("申请较多，平台正在限流。", 60)
            elif (status, error) == (503, "paused"):
                self._finish(row, "paused")
            elif (status, error) == (400, "clock"):
                self._retry("请校准电脑时间。", 30)
            elif status == 409 and error in (
                "already_pending",
                "unavailable_device",
                "conflict",
            ):
                self._finish(row, "conflict")
            elif status == 401:
                self._finish(row, "missing")
            else:
                self._retry("暂时无法核对申请。")
            return
        if result.get("request_id") != row["request_id"]:
            raise ValueError
        state = result.get("state")
        fields = {"state", "request_id"}
        if state == "pending":
            code = result.get("code")
            expires = result.get("expires")
            if (
                result.keys() != fields | {"code", "expires"}
                or row["state"] == "cancelling"
                or not isinstance(code, str)
                or not re.fullmatch("[0-9]{8}", code)
                or type(expires) is not int
                or not 0 < expires < 253402214400
                or abs(expires - int(self.device._clock())) > 2400
                or row.get("code", code) != code
                or row.get("expires", expires) != expires
            ):
                raise ValueError
            self._save(
                {**row, "state": "pending", "code": code, "expires": expires},
                10 + secrets.randbelow(4),
            )
        elif result.keys() != fields:
            raise ValueError
        elif state == "approved":
            self._save({**row, "state": "claiming", "code": ""})
        elif state in ("rejected", "timeout", "cancelled", "revoked", "expired"):
            self._finish(row, state)
        else:
            raise ValueError

    def _claim(self, row):
        device = self.device
        # A separate device-signed challenge is required after approval. An
        # application response, even one claiming success, is never a grant.
        try:
            result = device.call("status", {})
        except DeviceError as exc:
            if exc.reason not in ("expired", "unauthorized"):
                raise
            with device._lock:
                if self._current() == row:
                    self._finish(
                        row, "expired" if exc.reason == "expired" else "missing"
                    )
            return False
        with device._lock:
            if self._current() == row:
                device._install(result.get("grant"), result.get("issuer"), online=True)
                return True
        return False

    def step(self):
        """One bounded sync turn. Return True only when a new grant was installed."""
        device = self.device
        with device._lock:
            row = self._current()
            action = _ACTIVE.get(row.get("state"))
            if not action or self._busy or time.monotonic() < self._next:
                return False
            now = int(device._clock())
            if action == "apply" and now > row["started"] + 1800:
                # Do not turn a forgotten offline click into a new request days later.
                # If an earlier response was lost, check its existing id once instead.
                action = "poll"
            self._busy = True
        try:
            if action != "claim":
                body = device._signed(
                    {
                        "kind": "rgb-enrollment-v1",
                        "action": action,
                        "at": now,
                        "device_id": device.device_id,
                        "request_id": row["request_id"],
                        "station": row["station"],
                        "nonce": secrets.token_hex(16),
                        "public_key": device._key.public_key().public_bytes_raw().hex(),
                    }
                )
                status, result = device._transport("status", body)
                with device._lock:
                    if self._current() != row:
                        return False
                    self._consume(row, status, result)
                    row = self._current()
                    if row.get("state") != "claiming":
                        return False
            return self._claim(row)
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            RecursionError,
            DeviceError,
        ) as exc:
            with device._lock:
                if self._current() == row:
                    self._retry(
                        str(exc)
                        if isinstance(exc, DeviceError)
                        else "平台暂时不可用，请检查网络。"
                    )
            return False
        finally:
            with device._lock:
                self._busy = False
