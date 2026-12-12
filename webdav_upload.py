"""Upload a Tracker export ZIP and verify the NAS archive receipt."""

import argparse
import base64
import getpass
import hashlib
import json
import ssl
import time
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from service import BatchError, IDENTIFIER, validate_manifest


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def transport(base, username, password, ca):
    url = urlsplit(base)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment):
        raise ValueError("use an HTTPS WebDAV base URL without credentials")
    context = ssl.create_default_context(cafile=ca)
    client = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()

    def request(method, path, body=None, size=None):
        headers = {"Authorization": f"Basic {auth}"}
        if size is not None:
            headers["Content-Length"] = str(size)
        try:
            verb = "GET" if method == "GET_SHA256" else method
            with client.open(Request(base.rstrip("/") + path, body, headers, method=verb), timeout=45) as response:
                if method == "GET_SHA256":
                    return response.status, hashlib.file_digest(response, "sha256").hexdigest().encode()
                return response.status, response.read(65536)
        except HTTPError as error:
            with error:
                return error.code, b""
    return request


def upload(path, request, wait=75):
    def require(method, target, statuses, *body):
        status, result = request(method, target, *body)
        if status not in statuses:
            raise BatchError(f"{method} {target} returned HTTP {status}")
        return status, result

    def put(target, body, size, digest):
        status, _ = require("PUT", target, {200, 201, 204, 403}, body, size)
        if status == 403:
            status, remote_digest = request("GET_SHA256", target)
            if status != 200 or remote_digest.decode() != digest:
                raise BatchError(f"NAS refused upload and no matching file exists: {target}")

    with ZipFile(path) as archive:
        with archive.open("manifest.json") as manifest:
            raw = manifest.read(1024 * 1024 + 1)
        metadata = validate_manifest(raw)
        device, batch = (metadata.get(key) for key in ("device_id", "batch_id"))
        if metadata.get("platform") != "android" or not all(
            isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (device, batch)
        ):
            raise BatchError("invalid Android archive identity")
        started = datetime.fromisoformat(metadata["capture_started"])
        if started.tzinfo is None:
            raise BatchError("capture_started requires a UTC offset")
        day = started.astimezone(ZoneInfo(metadata["timezone"])).date()
        files = metadata["files"]
        names = archive.namelist()
        if sorted(names) != sorted(["manifest.json", *(entry["path"] for entry in files)]):
            raise BatchError("ZIP differs from the manifest file list")
        for entry in files:
            size = entry.get("size_bytes", entry.get("bytes"))
            info = archive.getinfo(entry["path"])
            if info.file_size != size:
                raise BatchError(f"ZIP size mismatch: {info.filename}")
            with archive.open(info) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"].lower():
                    raise BatchError(f"ZIP SHA-256 mismatch: {info.filename}")

        folder = f"/raw/android/{device}"
        for segment in (*day.isoformat().split("-"), batch):
            folder += "/" + segment
            require("MKCOL", folder, {201, 405})
        for entry in files:
            name = entry["path"]
            with archive.open(name) as stream:
                put(f"{folder}/{name}", stream, archive.getinfo(name).file_size, entry["sha256"].lower())
        put(f"{folder}/manifest.json", raw, len(raw), hashlib.sha256(raw).hexdigest())

    receipt_path = folder.replace("/raw/", "/receipts/", 1) + ".json"
    expected = hashlib.sha256(raw).hexdigest()
    deadline = time.monotonic() + wait
    while True:
        status, raw_receipt = require("GET", receipt_path, {200, 404})
        if status == 200:
            receipt = json.loads(raw_receipt)
            if receipt.get("status") != "archived" or receipt.get("manifest_sha256") != expected:
                raise BatchError("NAS receipt does not match the uploaded manifest")
            return receipt
        if time.monotonic() >= deadline:
            raise BatchError("NAS archive receipt has not arrived yet")
        time.sleep(min(2, max(0, deadline - time.monotonic())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--url", required=True, help="HTTPS endpoint ending in /screenTime")
    parser.add_argument("--user", required=True)
    parser.add_argument("--ca", help="PEM certificate for the NAS CA")
    args = parser.parse_args()
    try:
        request = transport(args.url, args.user, getpass.getpass("WebDAV password: "), args.ca)
        print(json.dumps(upload(args.archive, request)))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
