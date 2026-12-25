import json
import sqlite3
import tempfile
import unittest
import zlib
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from capture_fixtures import tag_info, tag_payload, write_tag_database
from core.field_tag_lookup import FieldTagError
from core.offline_tags import OfflineTagDatabase, discover_tag_databases
from core.progress_sync import SyncService
from test_acquisition_metadata import sample_metadata


class OfflineDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "拍照 # 100%"
        self.root.mkdir()
        self.path = write_tag_database(
            self.root / "field-tags-20261225-091000.sqlite3",
            tag_payload(entry=1, row="001"),
            tag_payload(entry=2, ck=True),
            tag_payload(entry=3, population_id=None, number="CS"),
        )

    def change(self, query, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(query, args)

    def test_readonly_queries_match_online_snapshot_and_keep_leading_zero(self):
        raw = self.path.read_bytes()
        database = OfflineTagDatabase.open(self.path)
        self.assertEqual(database.field_count, 3)
        self.assertEqual(database.lookup(" p1 ", 1), tag_info(entry=1, row="001"))
        self.assertEqual(database.lookup("P1", 7).photographer, {"id": 7, "display_name": "张三"})
        self.assertEqual(database.lookup("P1", 9).filename_prefix, "A1_行001")
        self.assertTrue(database.lookup("P2", 1).is_ck)
        self.assertIsNone(database.lookup("P3", 1).membership)
        for person in (None, True, 0, 999):
            with self.assertRaises(FieldTagError):
                database.lookup("P1", person)
        for code in ("P999", "A1", "P1' OR 1"):
            with self.assertRaises(FieldTagError):
                database.lookup(code, 1)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_discovery_ignores_queue_invalid_or_missing_file_never_created(self):
        queue = self.root / "progress.sqlite3"
        queue.touch()
        self.assertEqual(discover_tag_databases(self.root), [self.path])
        garbage = self.root / "fields.db"
        garbage.write_bytes(b"not a database")
        for candidate in (self.root / "missing.db", queue, garbage):
            with self.assertRaises(FieldTagError):
                OfflineTagDatabase.open(candidate)
        self.assertFalse((self.root / "missing.db").exists())
        self.assertEqual(queue.stat().st_size, 0)

    def test_wrong_version_broken_roster_and_truncation_are_not_used(self):
        original = self.path.read_bytes()
        for query in (
            "PRAGMA user_version=2", "DROP TABLE tags", "DELETE FROM photographers",
            "UPDATE manifest SET field_count=1", "UPDATE manifest SET exported_at='bad'",
            "UPDATE photographers SET display_name=' ' WHERE id=7"
        ):
            self.change(query)
            with self.subTest(query=query), self.assertRaises(FieldTagError):
                OfflineTagDatabase.open(self.path)
            self.path.write_bytes(original)
        self.path.write_bytes(original[:len(original) // 2])
        with self.assertRaises(FieldTagError):
            OfflineTagDatabase.open(self.path)

    def test_replaced_file_must_be_explicitly_reopened(self):
        database = OfflineTagDatabase.open(self.path)
        replacement = write_tag_database(self.root / "new.db", tag_payload(number="NEW"))
        replacement.replace(self.path)
        with self.assertRaisesRegex(FieldTagError, "更换"):
            database.lookup("P1", 1)
        self.assertEqual(OfflineTagDatabase.open(self.path).lookup("P1", 1).accession_no, "NEW")

    def test_mismatched_inactive_or_corrupt_payload_rejected(self):
        inactive = tag_payload()
        inactive["membership"]["is_active"] = False
        payloads = [
            b"invalid", zlib.compress(b"{"), zlib.compress(b"X" * (2 * 1024 * 1024)),
            zlib.compress(json.dumps(tag_payload(code="P2")).encode()),
            zlib.compress(json.dumps(tag_payload(number="bad/name")).encode()),
            zlib.compress(json.dumps(inactive).encode()),
        ]
        for payload in payloads:
            self.change("UPDATE tags SET payload=? WHERE code='P1'", (payload,))
            with self.assertRaises(FieldTagError):
                OfflineTagDatabase.open(self.path).lookup("P1", 1)


class OfflineProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []
        self.service = self.make_service()

    def make_service(self):
        service = SyncService(self.root, start=False, transport=self.transport)
        self.addCleanup(service.close)
        return service

    def transport(self, endpoint, key=None, records=None):
        self.calls.append((endpoint, key, records))
        if endpoint == "me":
            if key == "invalid":
                return 401, {}
            return 200, {"id": 7 if key == "a" else 1, "display_name": "张三"}
        if endpoint == "contexts":
            return 200, {"contexts": []}
        return 200, {"results": [{"capture_id": r["capture_id"], "status": "accepted"} for r in records]}

    def save(self, owner):
        info = tag_info()
        reporting = {
            **self.service.offline_snapshot(owner), **info.identity_payload(),
            "year": info.year, "location": info.location,
        }
        meta = replace(sample_metadata(), capture_id=str(uuid4()), field_tag_code=info.code,
                       accession_no=info.accession_no, filename=info.filename_prefix + "_Rep1_front.png")
        self.service.record(SimpleNamespace(reporting=reporting, metadata=meta))
        return meta.capture_id

    def test_no_http_at_idle_startup_offline_or_during_local_queue_repair(self):
        self.service.sync_once()
        self.service.register_key("a", {"id": 7})
        self.service.set_offline(True)
        self.service.register_key("b")
        self.assertFalse(self.service.keys)
        with patch.object(self.service.outbox, "enqueue", side_effect=OSError("disk full")):
            capture = self.save(7)
        self.assertIn(capture, self.service.failed_local)
        self.service.retry()
        self.service.sync_once()
        self.assertFalse(self.service.failed_local)
        self.assertEqual(self.service.outbox.summary()[0], 1)
        self.assertFalse(self.calls)
        self.service.set_offline(False)
        self.service.sync_once()
        self.assertFalse(self.calls)
        self.assertIn("#7", self.service.error)

    def test_switch_during_identity_request_cannot_send_or_restore_old_key(self):
        self.save(7)
        self.service.register_key("a")
        def delayed(*args):
            self.service.set_offline(True)
            return self.transport(*args)
        self.service._transport = delayed
        self.service.sync_once()
        self.assertFalse(self.service.users)
        self.assertEqual([call[0] for call in self.calls], ["me"])
        self.assertEqual(self.service.outbox.summary()[0], 1)

    def test_restart_requires_matching_verified_id_even_with_identical_names(self):
        self.service.set_offline(True)
        first, second = self.save(7), self.save(1)
        self.service.sync_once()
        self.service.close()
        other = self.make_service()
        other.sync_once()
        other.register_key("invalid")
        other.sync_once()
        self.assertFalse([call for call in self.calls if call[0] == "batch"])
        self.assertEqual(other.outbox.summary()[0], 2)
        other.register_key("b")
        other.sync_once()
        self.assertEqual(other.outbox.summary()[0], 1)
        self.assertEqual(other.outbox.pending()[0][0], first)
        other.register_key("a")
        other.sync_once()
        self.assertEqual(other.outbox.summary()[0], 0)
        self.assertEqual([
            (key, row["capture_id"], row["offline_photographer_id"])
            for endpoint, key, records in self.calls if endpoint == "batch" for row in records
        ], [("b", second, 1), ("a", first, 7)])

    def test_no_matching_user_on_server_error_or_timeout(self):
        with self.assertRaises(ValueError):
            self.service.offline_snapshot(None)
        self.save(7)
        self.service.register_key("a")
        self.service._transport = Mock(return_value=(503, {}))
        self.service.sync_once()
        for call in self.service._transport.call_args_list:
            self.assertNotEqual(call.args[0], "batch")
        self.assertEqual(self.service.outbox.summary()[0], 1)
