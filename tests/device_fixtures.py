"""Ephemeral identities for isolated tests only. No host credential access."""

import json
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from core.device_auth import DeviceClient, _encode


class MemoryVault:
    def __init__(self):
        self.raw = None

    def read(self):
        return self.raw

    def save(self, raw, first=False):
        if first and self.raw:
            raise FileExistsError
        self.raw = raw


class LabDevice:
    def __init__(self):
        self.now = int(time.time())
        self.issuer = Ed25519PrivateKey.generate()
        self.public = self.issuer.public_key().public_bytes_raw().hex()
        self.vault = MemoryVault()
        self.client = self.start()
        self.application = json.loads(self.client.application())
        self.grant = self.sign()
        self.client.install(self.grant, self.public)
        self.actions = []
        self.handler = None

    def start(self):
        return DeviceClient(self.vault, transport=self.transport, clock=lambda: self.now)

    def sign(self, seconds=90 * 86400):
        data = {
            **self.application["data"],
            "label": "一号测试机",
            "issued": self.now - 60,
            "expires": self.now + seconds,
            "kind": "rgb-grant-v1",
        }
        return {"data": data, "signature": self.issuer.sign(_encode(data)).hex()}

    def transport(self, action, body):
        request = json.loads(body)
        data = request["data"]
        assert data["device_id"] == self.application["data"]["device_id"]
        assert data["action"] == action and data["kind"] == "rgb-api-v1"
        public = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(self.application["data"]["public_key"])
        )
        public.verify(bytes.fromhex(request["signature"]), _encode(data))
        self.actions.append(action)
        if self.handler:
            return self.handler(action, data["payload"])
        if action == "status":
            return 200, {"grant": self.grant, "issuer": self.public}
        return 503, {}
