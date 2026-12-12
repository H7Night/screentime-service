import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

from webdav_upload import upload


class UploadTest(unittest.TestCase):
    def test_tracker_export_manifest_is_last_and_receipt_matches(self):
        payload = b""
        raw = json.dumps({
            "schema_version": 1, "platform": "android", "device_id": "test-phone",
            "batch_id": "sample", "capture_started": "2026-12-10T16:05:00Z",
            "timezone": "Asia/Shanghai",
            "files": [{"path": "usage-events.jsonl", "bytes": len(payload),
                       "sha256": hashlib.sha256(payload).hexdigest()}],
        }).encode()
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "batch.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr("manifest.json", raw)
                archive.writestr("usage-events.jsonl", payload)
            request = Mock(side_effect=lambda method, path, *args: (
                (200, json.dumps({"status": "archived", "manifest_sha256": hashlib.sha256(raw).hexdigest()}).encode())
                if method == "GET" else (201, b"")
            ))
            upload(path, request, wait=0)
        calls = [call.args[:2] for call in request.call_args_list]
        folder = "/raw/android/test-phone/2026/12/11/sample"
        self.assertEqual(calls[-3:], [
            ("PUT", folder + "/usage-events.jsonl"),
            ("PUT", folder + "/manifest.json"),
            ("GET", "/receipts/android/test-phone/2026/12/11/sample.json"),
        ])
