"""Real keys + in-memory test transport. No access to the production platform."""

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from core.device_auth import DeviceClient, DeviceError, _encode
from core.device_credentials import WindowsVault
from core.progress_sync import SyncService
from device_fixtures import MemoryVault
from test_qr_ui import QT_AVAILABLE, QApplication


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = int(time.time())
        self.t = 0
        self.requests = []
        self.vault = MemoryVault()
        self.signer = Ed25519PrivateKey.generate()
        self.pub = self.signer.public_key().public_bytes_raw()
        self.state = "pending"
        self.handler = None
        self.patch(
            "core.device_auth.ISSUER_SHA256", hashlib.sha256(self.pub).hexdigest()
        )
        self.patch("core.enrollment.time", Mock(monotonic=lambda: self.t))
        self.restart()

    def patch(self, target, replacement):
        mocked = patch(target, replacement)
        mocked.start()
        self.addCleanup(mocked.stop)

    def restart(self):
        self.client = DeviceClient(
            self.vault, transport=self.transport, clock=lambda: self.now
        )
        self.enroll = self.client.enrollment
        self.service = SyncService(
            Path(self.tmp.name) / "queue",
            start=False,
            device=self.client,
            transport=Mock(),
        )
        self.addCleanup(self.service.close)

    def grant(self, signer=None):
        data = dict(
            json.loads(self.client.application())["data"],
            kind="rgb-grant-v1",
            issued=self.now - 2,
            expires=self.now + 7776000,
            label="测试台 03",
        )
        return {
            "grant": {
                "data": data,
                "signature": (signer or self.signer).sign(_encode(data)).hex(),
            },
            "issuer": (signer or self.signer).public_key().public_bytes_raw().hex(),
        }

    def transport(self, action, blob):
        request = json.loads(blob)
        data = request["data"]
        assert action == "status"
        self.assertEqual(data["device_id"], self.client.device_id)
        self.assertNotIn(data["nonce"], [r["nonce"] for r in self.requests])
        self.requests.append(data)
        public = json.loads(self.client.application())["data"]["public_key"]
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(
            bytes.fromhex(request["signature"]), _encode(data)
        )
        if self.handler:
            return self.handler(data)
        if data["kind"] == "rgb-api-v1":
            self.assertEqual(data["action"], "status")
            return 200, self.grant()
        self.assertEqual(data["kind"], "rgb-enrollment-v1")
        self.assertEqual(
            set(data),
            {
                "kind",
                "action",
                "at",
                "device_id",
                "public_key",
                "request_id",
                "nonce",
                "station",
            },
        )
        self.assertEqual(data["public_key"], public)
        result = {"state": self.state, "request_id": data["request_id"]}
        if self.state == "pending":
            result.update(code="00340201", expires=self.now + 1800)
        return 200, result

    def step(self, seconds=0):
        self.t += seconds
        self.service.sync_once()

    def test_explicit_click_persists_and_polls_claim_separately(self):
        self.step()
        self.assertIsNone(self.vault.read())
        for bad in ["A" * 25, "<tag>", "机台\n3", "机台/4"]:
            with self.assertRaises(DeviceError):
                self.enroll.start(bad)
        self.enroll.start(" 测试台 03 ")
        self.assertFalse(self.requests)
        self.step()
        old_id = self.client.device_id
        self.assertEqual(self.enroll.view().code, "00340201")
        self.assertEqual(self.enroll.view().station, "测试台 03")
        for f in (
            self.enroll.start,
            self.client.check,
            lambda: self.client.find("测试"),
        ):
            with self.assertRaises(DeviceError):
                f()
        self.step(9)
        self.assertEqual(len(self.requests), 1)
        self.restart()
        self.assertEqual(self.enroll.view().code, "00340201")
        self.step()
        self.state = "approved"
        self.step(15)
        self.assertEqual(self.client.check(), old_id)
        self.assertEqual(
            [r["action"] for r in self.requests], ["apply", "poll", "poll", "status"]
        )
        self.assertEqual(len({r["request_id"] for r in self.requests[:-1]}), 1)
        self.assertFalse(self.enroll.view().active)
        self.assertNotIn(b"00340201", self.vault.read())
        self.restart()
        self.assertEqual(self.client.check(), old_id)
        with self.assertRaises(DeviceError):
            self.enroll.start()

    def test_deferred_empty_replay_backoff_and_expiry(self):
        self.enroll.start()
        self.handler = Mock(side_effect=OSError())
        self.step()
        self.step(10)
        self.assertEqual(len(self.requests), 1)
        self.handler = lambda _: (429, {"error": "throttled"})
        self.step(15)
        self.step(59)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]["request_id"], self.requests[1]["request_id"])
        self.assertIn("限流", self.enroll.view().message)
        self.handler = None
        self.now += 2000
        self.state = "timeout"
        self.step(12)
        self.step(500)
        self.assertEqual(self.enroll.view().state, "timeout")
        self.assertEqual(
            [r["action"] for r in self.requests], ["apply", "apply", "poll"]
        )
        self.assertFalse(self.client.enrolled)

    def test_terminal_responses_and_explicit_reapply(self):
        for state in ("timeout", "rejected", "cancelled", "expired", "revoked"):
            self.state = state
            self.enroll.start()
            self.step()
            self.assertEqual(self.enroll.view().state, state)
            self.assertFalse(self.enroll.view().active)
            self.assertFalse(self.client.enrolled)
        self.assertEqual(len({r["request_id"] for r in self.requests}), 5)
        self.handler = lambda _: (503, {"error": "paused"})
        self.enroll.start()
        self.step()
        self.assertEqual(self.enroll.view().state, "paused")
        self.step(100)
        self.assertEqual(len(self.requests), 6)

    def test_stale_or_malformed_response_cannot_authorize(self):
        self.enroll.start()
        for reply in [
            lambda _: (200, {"state": "approved", "request_id": "other"}),
            lambda r: (
                200,
                {
                    "state": "pending",
                    "code": 123,
                    "expires": 0,
                    "request_id": r["request_id"],
                },
            ),
            lambda _: (200, self.grant()),
            lambda r: (
                200,
                {"state": "approved", "request_id": r["request_id"], **self.grant()},
            ),
            lambda _: (200, []),
        ]:
            self.handler = reply
            self.step(180)
            self.assertEqual(self.enroll.view().state, "sending")
            self.assertFalse(self.client.enrolled)
        self.handler = None
        self.step(180)
        self.assertEqual(self.enroll.view().state, "pending")
        self.handler = lambda r: (
            200,
            {
                "state": "pending",
                "request_id": r["request_id"],
                "code": "12345678",
                "expires": self.now + 1800,
            },
        )
        self.step(180)
        self.assertEqual(self.enroll.view().code, "00340201")

    def test_first_online_issuer_pin_and_signed_claim(self):
        self.enroll.start()
        other = Ed25519PrivateKey.generate()
        self.handler = lambda r: (
            200,
            self.grant(other)
            if r["action"] == "status"
            else {"state": "approved", "request_id": r["request_id"]},
        )
        self.step()
        self.assertFalse(self.client.enrolled)
        self.assertEqual(self.enroll.view().state, "claiming")
        self.assertIn("公钥", self.enroll.view().message)
        self.handler = lambda _: (
            200,
            {"grant": self.grant(other)["grant"], "issuer": self.pub.hex()},
        )
        self.step(200)
        self.assertFalse(self.client.enrolled)
        self.handler = None
        self.restart()
        self.step()
        self.assertTrue(self.client.enrolled)
        self.assertEqual(
            [r["action"] for r in self.requests],
            ["apply", "status", "status", "status"],
        )

    def test_cancel_in_flight_single_flight_and_offline_install(self):
        self.enroll.start()
        self.step()
        entered, release = threading.Event(), threading.Event()

        def held(r):
            entered.set()
            release.wait(4)
            return 200, {"state": "approved", "request_id": r["request_id"]}

        self.handler = held
        self.t += 100
        worker = threading.Thread(target=self.enroll.step)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(self.enroll.step())
            self.enroll.withdraw()
            self.assertEqual(self.enroll.view().state, "cancelling")
        finally:
            release.set()
            worker.join(4)
        self.assertFalse(self.client.enrolled)
        self.handler = None
        self.state = "cancelled"
        self.restart()
        self.step()
        self.assertEqual(
            [r["action"] for r in self.requests], ["apply", "poll", "cancel"]
        )
        self.assertEqual(self.enroll.view().state, "cancelled")
        self.enroll.start()
        self.state = "pending"
        self.step()
        offline = self.grant()
        self.client.install(offline["grant"], offline["issuer"])
        self.assertFalse(self.enroll.view().active)
        self.assertFalse(self.enroll.step())
        self.assertEqual(len(self.requests), 4)

    def test_claim_expired_during_offline_gap_can_refresh_after_renewal(self):
        self.enroll.start()
        self.handler = lambda r: (
            (403, {"error": "expired"})
            if r["action"] == "status"
            else (200, {"state": "approved", "request_id": r["request_id"]})
        )
        self.step()
        self.assertEqual(self.enroll.view().state, "expired")
        self.assertFalse(self.enroll.view().active)
        self.assertFalse(self.client.enrolled)
        self.handler = None
        self.client.refresh()
        self.assertTrue(self.client.enrolled)

    def test_offline_preserved_while_claim_returns(self):
        self.enroll.start()
        self.state = "approved"
        foreign = Ed25519PrivateKey.generate()
        other = self.grant(foreign)

        def handler(r):
            if r["action"] == "status":
                self.client.install(other["grant"], other["issuer"])
                return 200, self.grant()
            return 200, {"state": "approved", "request_id": r["request_id"]}

        self.handler = handler
        self.step()
        self.assertTrue(self.client.enrolled)
        self.assertEqual(json.loads(self.vault.read())["issuer"], other["issuer"])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_recover_pending_dpapi_redacted(self):
        with patch.dict(os.environ, LOCALAPPDATA=self.tmp.name):
            self.vault = WindowsVault()
            self.restart()
            self.enroll.start("测量台03")
            self.step()
            self.assertNotIn(b"00340201", self.vault.path.read_bytes())
            self.assertNotIn(
                self.client.device_id.encode(), self.vault.path.read_bytes()
            )
            self.restart()
            self.assertEqual(self.enroll.view().code, "00340201")
            self.state = "approved"
            self.step()
            self.restart()
            self.assertTrue(self.client.enrolled)

    @unittest.skipUnless(QT_AVAILABLE, "PyQt6")
    def test_dialog_can_close_during_poll_and_reopen(self):
        from ui.device_access import DeviceDialog, Registration

        app = QApplication.instance() or QApplication([])
        reg = Registration(self.service, None)
        dlg = DeviceDialog(self.service)
        dlg.show()
        dlg.station.setText("采集 3")
        dlg.apply_button.click()
        self.assertFalse(self.requests)
        self.step()
        dlg._render()
        app.processEvents()
        self.assertEqual(dlg.code.text(), "0034  0201")
        self.assertFalse(dlg.apply_button.isVisible())
        self.assertTrue(dlg.load.isEnabled())
        self.assertTrue(dlg.export.isEnabled())
        reg.status()
        self.assertIn("待审批", reg.manage.text())
        dlg.close()
        self.state = "approved"
        self.step(20)
        reg.status()
        self.assertIn("已授权", reg.manage.text())
        dlg2 = DeviceDialog(self.service)
        self.assertIn("测试台 03", dlg2.status.text())
        self.assertTrue(dlg2.online.isHidden())
        for widget in (dlg, dlg2, reg):
            widget.close()
            widget.deleteLater()
        app.processEvents()
