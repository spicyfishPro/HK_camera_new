"""RGB Capture 设备登记、离线授权和具名签名请求。证书不是可复制使用的 Bearer。"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import secrets
import ssl
import threading
import time
from datetime import datetime
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .device_credentials import system_vault
from .network import https_context
from .enrollment import DeviceError, Enrollment

API_PREFIX = "/seed-inventory/api/v1/capture-device/"
STUDENT_BASE = 1 << 40
TRANSIENT_TAG_HTTP = frozenset({408, 500, 502, 503, 504})


# SHA-256 of the site's raw public verification key. Key rotation requires
# a trusted client update or an explicitly verified offline import.
ISSUER_SHA256 = "70d02c854ba7fe6fa2982fa9d19ffa80a63283ed01c9510efefa2a276e8ab689"


def number(uid):
    return "S" + str(uid - STUDENT_BASE) if uid > STUDENT_BASE else "U" + str(uid)


def _encode(data):
    return json.dumps(
        data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _valid_hex(s, size=64):
    return isinstance(s, str) and len(s) == size and bool(re.fullmatch("[0-9a-f]+", s))


def _post(action, body):
    # Direct HTTPS only, using the OS trust store. No redirects, proxy variables or cookies.
    conn = http.client.HTTPSConnection("wheat.cau.edu.cn", timeout=6, context=https_context())
    try:
        conn.request(
            "POST",
            API_PREFIX + action + "/",
            body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        res = conn.getresponse()
        # 网关暂时不可用时可能只返回 HTML。查码仅依据状态码重试，不解析错误页。
        if action == "tag" and res.status in TRANSIENT_TAG_HTTP:
            return res.status, {}
        raw = res.read(524289)
        if len(raw) > 524288 or res.headers.get_content_type() != "application/json":
            raise DeviceError("平台响应异常，请检查网络。")
        # 限长 read 对提前到达的 EOF 不一定抛异常。即使残片能解析成 JSON，
        # 也不能拿一个尚未收全的成功响应核验挂牌。分块响应由 http.client 自行检查。
        if action == "tag" and res.status == 200 and res.length:
            raise http.client.IncompleteRead(raw, res.length)
        return res.status, json.loads(raw)
    finally:
        conn.close()


def validated_candidates(hits, name):
    if not isinstance(hits, list):
        raise DeviceError("无法核对拍摄名单。")
    found = {}
    for item in hits:
        if (
            not isinstance(item, dict)
            or item.get("display_name") != name
            or type(item.get("id")) is not int
            or not 0 < item["id"] < 2**53
            or item["id"] in found
            or not isinstance(item.get("year", ""), str)
            or not re.fullmatch(r"(?:[12][0-9]{3})?", item.get("year", ""))
        ):
            raise DeviceError("拍摄名单不完整，请更新名单。")
        found[item["id"]] = {"id": item["id"], "display_name": name, "year": item.get("year", "")}
    if not found:
        raise DeviceError("未找到该姓名，请核对全名或请管理员更新拍摄名单。")
    return list(found.values())


class DeviceClient:
    def __init__(self, vault=None, *, transport=None, clock=time.time):
        self._vault = vault if vault is not None else system_vault()
        self._transport = transport or _post
        self._clock = clock
        self._lock = threading.RLock()
        self._state = {}
        self._key = None
        self.enrollment = Enrollment(self)
        self._error = ""
        try:
            raw = self._vault.read()
            if raw is not None:
                state = json.loads(raw)
                self._key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(state["secret"]))
                if (
                    str(UUID(state["device_id"])) != state["device_id"]
                    or type(state["seen"]) is not int
                ):
                    raise ValueError
                self._state = state
                if state.get("grant"):
                    self._verify(state["grant"], state["issuer"])
        except (
            OSError,
            ValueError,
            AttributeError,
            KeyError,
            TypeError,
            RecursionError,
            DeviceError,
        ):
            self._error = "设备凭据无法读取，请使用原电脑和系统账号，并检查凭据访问权限。切勿覆盖原凭据。"

    @property
    def credential_error(self):
        return self._error

    @property
    def device_id(self):
        return self._state.get("device_id", "")

    @property
    def fingerprint(self):
        if not self._key:
            return ""
        return hashlib.sha256(self._key.public_key().public_bytes_raw()).hexdigest()[:16]

    @property
    def enrolled(self):
        return bool(self._state.get("grant") and not self._error and not self._state.get("revoked"))

    @property
    def label(self):
        grant = self._state.get("grant")
        return grant["data"]["label"] if grant and not self._error else ""

    @property
    def expiry(self):
        grant = self._state.get("grant")
        return (
            datetime.fromtimestamp(grant["data"]["expires"]) if grant and not self._error else None
        )

    def _save(self, first=False, **values):
        updated = {**self._state, **values}
        try:
            self._vault.save(_encode(updated), first=first)
        except (OSError, ValueError):
            raise DeviceError("无法保护或保存本机凭据，请检查当前系统账号和凭据访问权限。") from None
        self._state = updated

    def _ready(self):
        if self._error:
            raise DeviceError(self._error)
        if self._state.get("revoked"):
            raise DeviceError("该设备授权已吊销，请联系管理员。")
        if not self.device_id:
            raise DeviceError("请打开「设备授权」联网申请或导出离线申请。")

    def _signed(self, data):
        return _encode({"data": data, "signature": self._key.sign(_encode(data)).hex()})

    def application(self):
        with self._lock:
            if not self.device_id and not self._error:
                self._key = Ed25519PrivateKey.generate()
                self._save(
                    first=True,
                    device_id=str(uuid4()),
                    secret=self._key.private_bytes_raw().hex(),
                    seen=0,
                )
            self._ready()
            return self._signed(
                {
                    "kind": "rgb-request-v1",
                    "device_id": self.device_id,
                    "public_key": self._key.public_key().public_bytes_raw().hex(),
                }
            )

    def _verify(self, grant, issuer):
        try:
            if not (
                _valid_hex(issuer)
                and isinstance(grant, dict)
                and grant.keys() == {"data", "signature"}
                and _valid_hex(grant["signature"], 128)
            ):
                raise ValueError
            data = grant["data"]
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(issuer)).verify(
                bytes.fromhex(grant["signature"]), _encode(data)
            )
            if (
                not isinstance(data, dict)
                or data.get("kind") != "rgb-grant-v1"
                or data["device_id"] != self.device_id
                or data["public_key"] != self._key.public_key().public_bytes_raw().hex()
                or not isinstance(data["label"], str)
                or not 0 < len(data["label"]) <= 60
                or not data["label"].isprintable()
                or type(data["issued"]) is not int
                or type(data["expires"]) is not int
                or not 0 < data["issued"] < data["expires"] < 253402214400
            ):
                raise ValueError
        except (ValueError, InvalidSignature, KeyError, TypeError, RecursionError):
            raise DeviceError("授权无效或不属于这台电脑，请核对签发公钥和设备申请。") from None
        return data

    def install(self, grant, issuer=None):
        self._install(grant, issuer, online=False)

    def _install(self, grant, issuer, *, online):
        with self._lock:
            self._ready()
            pinned = self._state.get("issuer")
            if pinned and issuer and pinned != issuer:
                raise DeviceError("签发公钥发生变化，请联系管理员核对。")
            issuer = pinned or issuer
            if not issuer:
                raise DeviceError("首次离线导入需要管理员提供的 capture-issuer.pub 验签公钥。")
            data = self._verify(grant, issuer)
            if online and not pinned and hashlib.sha256(bytes.fromhex(issuer)).hexdigest() != ISSUER_SHA256:
                raise DeviceError("首次联网签发公钥不匹配，未安装授权。请联系管理员。")
            now = int(self._clock())
            old_expiry = self._state.get("grant", {}).get("data", {}).get("expires", 0)
            if data["expires"] < old_expiry:
                raise DeviceError("这是旧授权，请使用有效期更长的授权文件。")
            # Only the fixed HTTPS service can confirm that a corrected clock
            # is in sync. Importing an old file cannot reset a local expiry.
            if now < data["issued"] or (not online and now + 300 < self._state["seen"]):
                raise DeviceError("本机时间有误，请校准系统时钟。")
            if now >= data["expires"] or (
                not online and data["expires"] <= self._state.get("expired", 0)
            ):
                raise DeviceError("授权已到期，请管理员续期。")
            self._save(
                grant=grant,
                issuer=issuer,
                seen=now if online else max(now, self._state["seen"]),
                expired=0,
                enrollment=None,
            )

    def check(self):
        """Validate locally at registration, every new row and every shutter press."""
        with self._lock:
            self._ready()
            if not self.enrolled:
                raise DeviceError("本机尚未授权，请联网申请或导入授权文件。")
            data = self._state["grant"]["data"]
            now = int(self._clock())
            if now < data["issued"] or now + 300 < self._state["seen"]:
                raise DeviceError("本机时间有误，请校准系统时钟。")
            if now >= data["expires"] or data["expires"] <= self._state.get("expired", 0):
                if now >= data["expires"] and not self._state.get("expired") == data["expires"]:
                    self._save(expired=data["expires"])
                raise DeviceError("设备授权已到期，请管理员续期后更新。")
            if now > self._state["seen"] + 60:
                self._save(seen=now)
            return self.device_id

    def call(self, action, payload):
        if action not in {"status", "people", "tag", "batch"}:
            raise ValueError("未知设备操作")
        with self._lock:
            self._ready()
            if action != "status":
                self.check()
            body = self._signed(
                {
                    "kind": "rgb-api-v1",
                    "action": action,
                    "device_id": self.device_id,
                    "nonce": secrets.token_hex(16),
                    "at": int(self._clock()),
                    "payload": payload,
                }
            )
        try:
            status, result = self._transport(action, body)
        except (OSError, http.client.IncompleteRead) as exc:
            if action == "tag":
                if isinstance(exc, ssl.SSLError) and not isinstance(exc, (ssl.SSLEOFError, ssl.SSLZeroReturnError)):
                    raise DeviceError("挂牌服务安全连接失败，请检查系统时间和网络。") from None
                raise DeviceError("挂牌连接中断或超时。", reason="tag_transport") from None
            raise DeviceError("无法连接平台，待同步记录已保留。") from None
        except (http.client.HTTPException, ValueError, RecursionError):
            if action == "tag":
                raise DeviceError("挂牌服务响应异常，请检查网络。") from None
            raise DeviceError("无法连接平台，待同步记录已保留。") from None
        if action == "tag" and status in TRANSIENT_TAG_HTTP:
            raise DeviceError(f"挂牌服务暂不可用（HTTP {status}）。", reason="tag_unavailable")
        if not isinstance(result, dict):
            raise DeviceError("平台响应异常。")
        if status == 200:
            if action != "status":
                self.check()
            return result
        reason = result.get("error")
        with self._lock:
            if status == 403 and reason == "revoked":
                self._state["revoked"] = True
                self._save(revoked=True)
            elif status == 403 and reason == "expired" and self.enrolled:
                self._save(expired=self._state["grant"]["data"]["expires"])
        messages = {
            "revoked": "该设备授权已吊销，请联系管理员。",
            "expired": "设备授权已到期，请联系管理员续期。",
            "unauthorized": "未找到本机有效授权，请管理员核对设备申请。",
            "clock": "设备时间与平台相差过大，请校准电脑时间。",
            "person_changed": "登记人信息已变化，请重新输入姓名。",
            "not_found": "未找到该挂牌，或材料已停用。",
            "throttled": ("挂牌请求过于频繁，请稍后重新核验。" if action == "tag"
                          else "设备请求过于频繁，稍后将自动重试。"),
        }
        raise DeviceError(
            messages.get(str(reason), f"平台暂未接受请求（HTTP {status}）。"),
            reason=reason if (status, reason) in ((403, "expired"), (401, "unauthorized")) else "",
        )

    def refresh(self):
        # Only the fixed trusted HTTPS endpoint can bootstrap an issuer online.
        result = self.call("status", {})
        self._install(result.get("grant"), result.get("issuer"), online=True)

    def find(self, name):
        return validated_candidates(self.call("people", {"name": name}).get("matches"), name)

    def tag(self, code, person):
        data = self.call(
            "tag", {"code": code, "person_id": person["id"], "person_name": person["display_name"]}
        )
        if data.get("photographer") != {"id": person["id"], "display_name": person["display_name"]}:
            raise DeviceError("平台返回的登记人不一致，请重新核对。")
        return data
