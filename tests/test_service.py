import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from service import BatchError, archive_batch, open_db, process_batch, publish, report, scan, split_days


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.batch = self.root / "state/incoming/android/phone/2026/12/10/batch"
        self.batch.mkdir(parents=True)
        self.manifest = self.batch / "manifest.json"
        self.events = self.batch / "usage-events.jsonl"
        events = [
            {"package_name": "example.app", "event_type": 1, "timestamp_ms": 1796917500000},
            {"package_name": "example.app", "event_type": 2, "timestamp_ms": 1796919300000},
        ]
        self.events.write_text("".join(json.dumps(event) + "\n" for event in events))
        self.metadata = {
            "schema_version": 1, "device_id": "phone", "batch_id": "batch",
            "platform": "android", "device_name": "Example phone",
            "files": [{"path": self.events.name, "size_bytes": self.events.stat().st_size,
                       "sha256": hashlib.sha256(self.events.read_bytes()).hexdigest()}],
        }
        self.write_manifest()
        self.db = open_db(self.root)
        self.addCleanup(self.db.close)

    def write_manifest(self):
        self.manifest.write_text(json.dumps(self.metadata))

    def test_scan_archives_and_splits_without_duplicate(self):
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)
        self.assertTrue((self.root / "state/receipts/android/phone/2026/12/10/batch.json").is_file())
        rows = self.db.execute("SELECT day, duration_ms FROM sessions ORDER BY day").fetchall()
        self.assertEqual(rows, [("2026-12-10", 900000), ("2026-12-11", 900000)])
        report(self.root, self.db)
        self.assertIn("900", (self.root / "reports/daily/2026-12-10.csv").read_text())

    def test_tracker_bytes_manifest_is_archived_without_rewriting(self):
        entry = self.metadata["files"][0]
        entry["bytes"] = entry.pop("size_bytes")
        self.write_manifest()
        original = self.manifest.read_bytes()
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)
        archived = self.root / "raw/android/phone/2026/12/10/batch"
        self.assertEqual((archived / "manifest.json").read_bytes(), original)
        self.assertEqual(self.db.execute("SELECT SUM(duration_ms) FROM sessions").fetchone()[0], 1800000)
        self.events.write_bytes(b"corrupt")
        # A fresh archive must still validate the bytes field.
        import shutil
        shutil.rmtree(archived)
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 1)

    def test_conflicting_size_aliases_are_rejected(self):
        self.metadata["files"][0]["bytes"] = 0
        self.write_manifest()
        with self.assertRaises(BatchError):
            archive_batch(self.root, self.manifest)

    def test_overlapping_batches_do_not_double_count_same_app(self):
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)
        second = self.batch.with_name("batch-next")
        second.mkdir()
        events = [
            {"package_name": "example.app", "event_type": 1, "timestamp_ms": 1796918400000},
            {"package_name": "example.app", "event_type": 2, "timestamp_ms": 1796920200000},
        ]
        payload = "".join(json.dumps(event) + "\n" for event in events).encode()
        (second / self.events.name).write_bytes(payload)
        self.metadata["batch_id"] = "batch-next"
        self.metadata["files"][0].update(size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
        (second / "manifest.json").write_text(json.dumps(self.metadata))
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)
        duration = self.db.execute("SELECT SUM(duration_ms) FROM sessions").fetchone()[0]
        self.assertEqual(duration, 2700000)

    def test_bad_hash_is_retryable(self):
        original = self.events.read_bytes()
        self.events.write_bytes(original.replace(b"example", b"changed"))
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 1)
        self.assertFalse(any((self.root / "raw").rglob("manifest.json")))
        self.events.write_bytes(original)
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)

    def test_archived_conflict_keeps_original(self):
        path = archive_batch(self.root, self.manifest)
        previous = (path / self.events.name).read_bytes()
        self.events.write_bytes(previous.replace(b"example", b"changed"))
        self.metadata["files"][0]["sha256"] = hashlib.sha256(self.events.read_bytes()).hexdigest()
        self.write_manifest()
        with self.assertRaises(BatchError):
            archive_batch(self.root, self.manifest)
        self.assertEqual((path / self.events.name).read_bytes(), previous)

    def test_path_escape_and_missing_manifest_are_not_imported(self):
        self.metadata["files"][0]["path"] = "../usage-events.jsonl"
        self.write_manifest()
        with self.assertRaises(BatchError):
            archive_batch(self.root, self.manifest)
        self.manifest.unlink()
        self.assertEqual(scan(self.root, self.db, "Asia/Shanghai"), 0)
        self.assertFalse(any((self.root / "raw").rglob("manifest.json")))

    def test_aw_retry_checks_remote_events(self):
        path = archive_batch(self.root, self.manifest)
        process_batch(self.db, path, "Asia/Shanghai")
        events = []

        def aw(url, method="GET", body=None):
            if url.endswith("/buckets/"):
                return {"aw-watcher-android_phone": {}}
            if method == "POST":
                events.extend(body)
                if len(events) == 1:
                    raise OSError("response lost after save")
            return events

        with patch("service.aw_request", side_effect=aw):
            with self.assertRaises(OSError):
                publish(self.db, "http://aw:5600")
            publish(self.db, "http://aw:5600")
            publish(self.db, "http://aw:5600")
        self.assertEqual(len(events), 2)
        self.assertEqual(sum(event["duration"] for event in events), 1800)

    def test_day_boundaries_follow_dst(self):
        zone = ZoneInfo("America/New_York")
        for month, day, hours in [(3, 8, 23), (11, 1, 25)]:
            with self.subTest(month=month):
                start = int(datetime(2026, month, day, tzinfo=zone).timestamp()) * 1000
                end = int(datetime(2026, month, day + 1, 0, 15, tzinfo=zone).timestamp()) * 1000
                chunks = list(split_days(start, end, zone))
                self.assertEqual([item[2] for item in chunks], [hours * 3600000, 900000])
