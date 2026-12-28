import http.client
import io
import json
import os
import sqlite3
import ssl
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from core.device_auth import DeviceClient, DeviceError, STUDENT_BASE, number
from core.device_credentials import WindowsVault
from core.offline_tags import OfflineTagDatabase
from core.progress_sync import DEVICE_PREFIX, SyncService
from capture_fixtures import tag_payload, write_tag_database
from device_fixtures import LabDevice, MemoryVault


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.lab = LabDevice()
        self.device = self.lab.client

    def test_tag_http_retries_interrupted_response_and_html_gateway_only(self):
        # 用实际 HTTP 解析器复现限长 read 在对端提前关闭时只返回部分字节的情况。
        device = DeviceClient(self.lab.vault, clock=lambda: self.lab.now)
        for status, mime, body, missing, reason in (
            (200, "application/json", b'{"code":', 12, "tag_transport"),
            (200, "application/json", b'{}', 20, "tag_transport"),
            (503, "text/html", b"<html>unavailable", 0, "tag_unavailable"),
            (200, "application/json", b'{"code":', 0, None),
            (404, "application/json", b'{"error":"not_found"}', 0, None),
        ):
            with self.subTest(status=status, missing=missing, body=body), \
                    patch("core.device_auth.https_context"), \
                    patch("core.device_auth.http.client.HTTPSConnection") as connection:
                sock = Mock()
                headers = (f"HTTP/1.1 {status} Test\r\nContent-Type: {mime}\r\n"
                           f"Content-Length: {len(body) + missing}\r\n\r\n")
                sock.makefile.return_value = io.BytesIO(headers.encode() + body)
                response = http.client.HTTPResponse(sock)
                response.begin()
                connection.return_value.getresponse.return_value = response
                with self.assertRaises(DeviceError) as caught:
                    device.call("tag", {"code": "P1"})
                self.assertEqual(caught.exception.reason or None, reason)
                connection.return_value.close.assert_called_once()

    def test_tag_tls_disconnect_retries_but_certificate_failure_does_not(self):
        for error, expected in ((ssl.SSLEOFError, "tag_transport"), (ssl.SSLZeroReturnError, "tag_transport"),
                                (ssl.SSLCertVerificationError, ""), (ssl.SSLError, "")):
            with self.subTest(error=error):
                self.lab.handler = Mock(side_effect=error())
                with self.assertRaises(DeviceError) as caught:
                    self.device.call("tag", {"code": "P1"})
                self.assertEqual(caught.exception.reason, expected)

    def test_grant_copy_tampering_and_reprovision(self):
        lab = self.lab
        assert set(lab.application["data"]) == {"kind", "device_id", "public_key"}
        self.assertEqual(self.device.check(), self.device.device_id)
        self.assertEqual(self.device.application(), lab.start().application())
        other = LabDevice().client
        with self.assertRaises(DeviceError):
            other.install(lab.grant, lab.public)
        other = DeviceClient(MemoryVault(), transport=Mock())
        other.application()
        with self.assertRaisesRegex(DeviceError, "不属于"):
            other.install(lab.grant, lab.public)
        with self.assertRaisesRegex(DeviceError, "公钥发生变化"):
            self.device.install(lab.grant, "f" * 64)
        fake = dict(lab.grant, data={**lab.grant["data"], "expires": lab.now + 999999999})
        with self.assertRaises(DeviceError):
            self.device.install(fake)
        self.assertEqual(self.device.check(), lab.start().check())
        self.assertFalse(lab.actions)

    def test_expiry_offline_clock_rollback_online_renewal_and_revocation(self):
        lab = self.lab
        lab.now += 91 * 86400
        with self.assertRaisesRegex(DeviceError, "到期"):
            self.device.check()
        lab.now -= 2 * 86400
        with self.assertRaisesRegex(DeviceError, "到期"):
            lab.start().check()
        lab.now += 2 * 86400
        lab.grant = lab.sign()
        self.device.refresh()
        self.assertEqual(lab.start().check(), self.device.device_id)
        lab.now -= 1200
        with self.assertRaisesRegex(DeviceError, "时间"):
            self.device.check()
        lab.now += 1200
        lab.handler = lambda *_: (403, {"error": "revoked"})
        with self.assertRaisesRegex(DeviceError, "已吊销"):
            self.device.refresh()
        for client in (self.device, lab.start()):
            with self.assertRaisesRegex(DeviceError, "已吊销"):
                client.install(lab.grant, lab.public)
            with self.assertRaisesRegex(DeviceError, "已吊销"):
                client.check()

    def test_clock_correction_requires_verified_live_status(self):
        lab = self.lab
        lab.now += 100 * 86400
        with self.assertRaisesRegex(DeviceError, "到期"):
            self.device.check()
        lab.now -= 100 * 86400
        with self.assertRaisesRegex(DeviceError, "到期"):
            self.device.install(lab.grant)
        lab.handler = lambda *_: (400, {"error": "clock"})
        with self.assertRaisesRegex(DeviceError, "校准"):
            self.device.refresh()
        with self.assertRaisesRegex(DeviceError, "到期"):
            lab.start().check()
        lab.handler = None
        self.device.refresh()
        self.assertEqual(lab.start().check(), self.device.device_id)

    def test_credential_failure_is_closed_and_not_overwritten(self):
        self.lab.vault.raw = b"unreadable"
        client = self.lab.start()
        for method in (client.application, client.check, client.refresh):
            with self.assertRaisesRegex(DeviceError, "无法读取"):
                method()
        self.assertEqual(self.lab.vault.read(), b"unreadable")

    @unittest.skipUnless(os.name == "nt", "仅 Windows 有 DPAPI")
    def test_current_windows_account_round_trip_and_corruption(self):
        with tempfile.TemporaryDirectory() as d:
            vault = WindowsVault()
            vault.path = Path(d) / "protected.dat"
            vault.save(b"unit_private_identity", first=True)
            self.assertNotIn(b"unit_private_identity", vault.path.read_bytes())
            self.assertEqual(vault.read(), b"unit_private_identity")
            data = bytearray(vault.path.read_bytes())
            data[-1] ^= 1
            vault.path.write_bytes(data)
            with self.assertRaises(OSError):
                vault.read()

    def test_named_offline_roster_and_old_database(self):
        with tempfile.TemporaryDirectory() as temp:
            p = write_tag_database(Path(temp) / "field-tags.sqlite3", tag_payload())
            old = OfflineTagDatabase.open(p)
            self.assertEqual(len(old.find_people("张三")), 2)
            conn = sqlite3.connect(p)
            try:
                conn.execute(
                    "CREATE TABLE device_people(id INTEGER PRIMARY KEY, name TEXT, year TEXT)"
                )
                conn.executemany(
                    "INSERT INTO device_people VALUES(?,?,?)",
                    [(STUDENT_BASE + 1, "同学甲", "2024"), (STUDENT_BASE + 4, "同学甲", "2025")],
                )
                conn.commit()
            finally:
                conn.close()
            new = OfflineTagDatabase.open(p)
            people = new.find_people("同学甲")
            self.assertEqual([p["year"] for p in people], ["2024", "2025"])
            self.assertEqual([number(p["id"]) for p in people], ["S1", "S4"])
            with self.assertRaises(DeviceError):
                new.find_people("同学")
            with self.assertRaises(DeviceError):
                new.find_people("张三")
            self.assertEqual(
                new.device_lookup("p1", people[1]).photographer,
                {"id": STUDENT_BASE + 4, "display_name": "同学甲"},
            )


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lab = LabDevice()
        self.root = Path(self.tmp.name)
        self.legacy = Mock()
        self.service = self.start()

    def start(self):
        return SyncService(self.root, transport=self.legacy, start=False, device=self.lab.start())

    def record(self, uid=12, name="示例甲"):
        person = {"id": uid, "display_name": name}
        rec = self.service.device_snapshot(person)
        meta = SimpleNamespace(
            capture_id=str(uuid4()),
            accession_no="R1",
            field_tag_code="P1",
            side="front",
            rep=1,
            mode="wheat",
            filename="R1_行1_Rep1_front.png",
            captured_at="2026-12-23T08:05:00+08:00",
        )
        context = {
            **rec,
            "year": 2026,
            "location": "示例",
            "schema_version": 2,
            "planting_entry_id": 1,
            "planting_plan_id": 1,
            "membership_id": 1,
            "global_material_id": str(uuid4()),
            "planting_population_id": 1,
            "section_id": 1,
        }
        self.service.record(SimpleNamespace(metadata=meta, reporting=context))
        return meta.capture_id

    def test_restart_mixed_owners_partial_reply_retry_and_idempotence(self):
        a, b = self.record(1), self.record(STUDENT_BASE + 3)
        self.assertTrue(
            all(row[2].startswith(DEVICE_PREFIX) for row in self.service.outbox.pending())
        )
        self.assertFalse(self.service.sync_once())
        self.legacy.assert_not_called()
        self.service.close()
        self.service = self.start()
        original = [json.loads(row[1]) for row in self.service.outbox.pending()]
        self.assertEqual([row["person_id"] for row in original], [1, STUDENT_BASE + 3])
        calls = []

        def post(action, payload):
            if action == "status":
                return 200, {"grant": self.lab.grant, "issuer": self.lab.public}
            self.assertEqual(action, "batch")
            self.assertEqual(payload["records"], original)
            calls.append(payload)
            if len(calls) == 1:
                return 200, {"results": [{"capture_id": a, "status": "accepted"}]}
            return 200, {
                "results": [
                    {"capture_id": a, "status": "duplicate"},
                    {"capture_id": b, "status": "accepted"},
                ]
            }

        self.lab.handler = post
        self.assertFalse(self.service.sync_once())
        self.assertEqual(self.service.outbox.summary()[0], 2)
        self.assertTrue(self.service.sync_once())
        self.assertEqual(self.service.outbox.summary()[0], 0)
        self.assertEqual(len(calls), 2)
        self.legacy.assert_not_called()

    def test_moved_queue_or_personal_key_does_not_claim_device_records(self):
        self.record()
        other = LabDevice()
        service = SyncService(self.root, device=other.client, start=False, transport=self.legacy)
        service.register_key("old-personal-key", {"id": 12})
        service._need_contexts = False
        self.assertTrue(service.sync_once())
        self.assertEqual(other.actions, ["status"])
        self.assertIn("其他设备", service.device_error)
        self.legacy.assert_not_called()
        self.assertEqual(len(service.outbox.pending()), 1)
        old = {"capture_id": str(uuid4()), "offline_photographer_id": 12}
        service.outbox.enqueue(old, "key:offline:12", 12)
        self.legacy.return_value = (
            200,
            {"results": [{"capture_id": old["capture_id"], "status": "accepted"}]},
        )
        self.assertTrue(service.outbox.legacy_waiting())
        service.sync_once()
        self.legacy.assert_called_once_with("batch", "old-personal-key", [old])
        self.assertFalse(service.outbox.legacy_waiting())
        self.assertEqual(len(service.outbox.pending()), 1)

    def test_26_pending_selector_and_retry_do_not_claim_device_records(self):
        cid = self.record()
        box = self.service.outbox
        for stage in ("initial", "rejected", "retry"):
            if stage == "rejected":
                box.update(cid, "device_rejected", "请核对")
                self.assertEqual(box.summary(), (1, "请核对"))
            if stage == "retry":
                box.retry()
            with box.connect() as db:
                # Exact selectors used by the previous release.
                db.execute('UPDATE records SET state="pending",error="" WHERE state="rejected"')
                self.assertFalse(
                    db.execute('SELECT id FROM records WHERE state="pending"').fetchall()
                )
                self.assertEqual(db.execute("SELECT owner FROM records").fetchone(), (None,))
        self.assertEqual(len(box.device_batch(self.service.device.device_id)), 1)
        record = json.loads(box.pending()[0][1])
        for actor, owner in (("device:old", None), ("key:offline:1", 1), (box.pending()[0][2], 1)):
            with self.assertRaises(ValueError):
                box.enqueue(dict(record, capture_id=str(uuid4())), actor, owner)
        self.assertEqual(box.summary()[0], 1)

    def test_expired_grant_renews_before_upload_and_wrong_identity_not_changed(self):
        self.record()
        self.lab.now += 100 * 86400
        self.assertFalse(self.service.sync_once())
        self.assertNotIn("batch", self.lab.actions)
        self.lab.grant = self.lab.sign()
        self.service.device.refresh()
        self.assertFalse(self.service.sync_once())
        self.assertIn("batch", self.lab.actions)
        self.assertEqual(self.service.outbox.summary()[0], 1)
