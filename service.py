"""Receive Android screen-time batches and publish normalized ActivityWatch events."""

import argparse
import csv
import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
HASH = re.compile(r"[a-fA-F0-9]{64}")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
LOG = logging.getLogger("screentimer")


class BatchError(ValueError):
    pass


def now_from_ms(value):
    return EPOCH + timedelta(milliseconds=value)


def utc_string(value):
    return now_from_ms(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def open_regular(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise BatchError(f"expected regular file: {path.name}")
    return os.fdopen(descriptor, "rb")


def parse_manifest(manifest):
    with open_regular(manifest) as stream:
        raw = stream.read(1024 * 1024 + 1)
    return raw, validate_manifest(raw)


def validate_manifest(raw):
    if len(raw) > 1024 * 1024:
        raise BatchError("manifest is too large")
    metadata = json.loads(raw)
    if not isinstance(metadata, dict) or metadata.get("schema_version") != 1:
        raise BatchError("unsupported manifest schema")
    files = metadata.get("files")
    if not isinstance(files, list) or not files:
        raise BatchError("manifest must list files")
    seen = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise BatchError("invalid file entry")
        name, size, digest = entry.get("path"), entry.get("size_bytes", entry.get("bytes")), entry.get("sha256")
        if not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or name in seen | {"manifest.json"}:
            raise BatchError("invalid or duplicate manifest filename")
        if type(size) is not int or size < 0 or not isinstance(digest, str) or not HASH.fullmatch(digest):
            raise BatchError("invalid file size or SHA-256")
        if any(key in entry and (type(entry[key]) is not int or entry[key] != size)
               for key in ("bytes", "size_bytes")):
            raise BatchError("conflicting file sizes")
        seen.add(name)
    return metadata


def archive_batch(root, manifest):
    incoming = root / "state/incoming"
    relative = manifest.parent.relative_to(incoming)
    if len(relative.parts) != 6:
        raise BatchError("expected platform/device/YYYY/MM/DD/batch")
    platform, device, year, month, day, batch = relative.parts
    if platform != "android" or not all(IDENTIFIER.fullmatch(value) for value in (device, batch)):
        raise BatchError("unsupported platform or invalid device/batch ID")
    collected = date.fromisoformat(f"{year}-{month}-{day}")
    if (year, month, day) != tuple(collected.isoformat().split("-")):
        raise BatchError("noncanonical date")
    if any((incoming / part).is_symlink() for part in [relative, *relative.parents]):
        raise BatchError("symlink in upload path")
    raw, metadata = parse_manifest(manifest)
    if (metadata.get("platform"), metadata.get("device_id"), metadata.get("batch_id")) != (
        platform, device, batch
    ):
        raise BatchError("manifest identity differs from upload path")
    archive = root / "raw" / relative
    archive.parent.mkdir(parents=True, exist_ok=True)
    # A single local lock protects archives and SQLite processing across CLI invocations.
    if archive.exists():
        if (archive / "manifest.json").read_bytes() != raw:
            raise BatchError("batch ID already exists with a different manifest")
        return archive
    for previous in (root / "raw" / platform / device).glob(f"*/*/*/{batch}"):
        if previous != archive:
            raise BatchError("batch ID already exists on another date")
    with tempfile.TemporaryDirectory(prefix=".batch-", dir=archive.parent) as work:
        staging = Path(work)
        for entry in metadata["files"]:
            name = entry["path"]
            size = entry.get("size_bytes", entry.get("bytes"))
            copied = 0
            digest = hashlib.sha256()
            with open_regular(manifest.parent / name) as source, (staging / name).open("wb") as target:
                while chunk := source.read(1024 * 1024):
                    copied += len(chunk)
                    if copied > size:
                        raise BatchError(f"size mismatch: {name}")
                    digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if copied != size or digest.hexdigest() != entry["sha256"].lower():
                raise BatchError(f"size or SHA-256 mismatch: {name}")
        atomic_write(staging / "manifest.json", raw.decode("utf-8"))
        staging.rename(archive)
        descriptor = os.open(archive.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return archive


def open_db(root):
    directory = root / "clean"
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "screentime.db")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS batches (
            platform TEXT NOT NULL, device TEXT NOT NULL, batch TEXT NOT NULL,
            manifest_sha256 TEXT NOT NULL, path TEXT NOT NULL,
            PRIMARY KEY (platform, device, batch)
        );
        CREATE TABLE IF NOT EXISTS sessions (
            platform TEXT NOT NULL, device TEXT NOT NULL, app TEXT NOT NULL,
            day TEXT NOT NULL, start_ms INTEGER NOT NULL, duration_ms INTEGER NOT NULL,
            source_batch TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (platform, device, app, start_ms, duration_ms)
        );
        CREATE INDEX IF NOT EXISTS session_app_intervals ON sessions (platform, device, app, start_ms);
    """)
    return db


def usage_intervals(path):
    if not path.exists():
        return []
    events = set()
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            try:
                entry = json.loads(line)
                app, kind, timestamp = entry["package_name"], entry["event_type"], entry["timestamp_ms"]
                if not isinstance(app, str) or not app or type(timestamp) is not int or type(kind) is not int:
                    raise ValueError("invalid event fields")
                if kind in (1, 2):
                    events.add((timestamp, kind, app))
            except (TypeError, KeyError, ValueError) as error:
                raise BatchError(f"invalid UsageEvents record at line {index}") from error
    open_apps = {}
    intervals = []
    for timestamp, kind, app in sorted(events):
        if kind == 1:
            open_apps.setdefault(app, timestamp)
        else:
            start = open_apps.pop(app, None)
            if start is not None and start < timestamp:
                intervals.append((app, start, timestamp))
    return intervals


def split_days(start, end, zone):
    while start < end:
        local_day = now_from_ms(start).astimezone(zone).date()
        tomorrow = local_day + timedelta(days=1)
        midnight = datetime.combine(tomorrow, datetime.min.time(), zone)
        boundary = (midnight.astimezone(UTC) - EPOCH) // timedelta(milliseconds=1)
        stop = min(end, boundary)
        yield local_day.isoformat(), start, stop - start
        start = stop


def uncovered_intervals(db, platform, device, app, start, end):
    rows = db.execute(
        "SELECT start_ms, start_ms + duration_ms FROM sessions"
        " WHERE platform = ? AND device = ? AND app = ?"
        " AND start_ms < ? AND start_ms + duration_ms > ? ORDER BY start_ms",
        (platform, device, app, end, start),
    ).fetchall()
    for existing_start, existing_end in rows:
        if start < existing_start:
            yield start, existing_start
        start = max(start, existing_end)
    if start < end:
        yield start, end


def process_batch(db, archive, timezone):
    raw, metadata = parse_manifest(archive / "manifest.json")
    platform, device, batch = (metadata[key] for key in ("platform", "device_id", "batch_id"))
    identity = (platform, device, batch)
    if db.execute("SELECT 1 FROM batches WHERE (platform, device, batch) = (?, ?, ?)", identity).fetchone():
        return
    zone = ZoneInfo(timezone)
    with db:
        for app, start, end in usage_intervals(archive / "usage-events.jsonl"):
            for new_start, new_end in uncovered_intervals(db, platform, device, app, start, end):
                db.executemany(
                    "INSERT INTO sessions (platform, device, app, day, start_ms, duration_ms, source_batch)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ((platform, device, app, day, timestamp, duration, batch)
                     for day, timestamp, duration in split_days(new_start, new_end, zone)),
                )
        db.execute(
            "INSERT INTO batches VALUES (?, ?, ?, ?, ?)",
            (*identity, hashlib.sha256(raw).hexdigest(), str(archive.relative_to(archive.parents[6]))),
        )


def scan(root, db, timezone):
    incoming = root / "state/incoming"
    failures = 0
    for manifest in sorted(incoming.glob("*/*/*/*/*/*/manifest.json")):
        try:
            archive = archive_batch(root, manifest)
            relative = archive.relative_to(root / "raw")
            receipt = root / "state/receipts" / relative.with_suffix(relative.suffix + ".json")
            atomic_write(receipt, json.dumps({
                "status": "archived",
                "manifest_sha256": hashlib.sha256((archive / "manifest.json").read_bytes()).hexdigest(),
            }) + "\n")
        except (BatchError, OSError, ValueError) as error:
            LOG.warning("upload %s pending: %s", manifest.parent.relative_to(incoming), error)
            failures += 1
    for manifest in sorted((root / "raw").glob("*/*/*/*/*/*/manifest.json")):
        try:
            process_batch(db, manifest.parent, timezone)
        except (BatchError, OSError, ValueError) as error:
            LOG.error("archive %s pending normalization: %s", manifest.parent.relative_to(root), error)
            failures += 1
    return failures


def aw_request(url, method="GET", body=None):
    key = os.environ.get("AW_API_KEY")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = json.dumps(body).encode() if body is not None else None
    with urlopen(Request(url, data=payload, headers=headers, method=method), timeout=15) as response:
        result = response.read()
        return json.loads(result) if result else None


def publish(db, server):
    endpoint = server.rstrip("/") + "/api/0/buckets/"
    rows = db.execute(
        "SELECT rowid, platform, device, app, start_ms, duration_ms"
        " FROM sessions WHERE published = 0 ORDER BY platform, device, start_ms"
    ).fetchall()
    if not rows:
        return
    buckets = aw_request(endpoint)
    for rowid, platform, device, app, start, duration in rows:
        bucket = f"aw-watcher-{platform}_{device}"
        url = endpoint + quote(bucket, safe="")
        if bucket not in buckets:
            aw_request(url, "POST", {"type": "currentwindow", "client": f"aw-watcher-{platform}", "hostname": device})
            buckets[bucket] = {}
        event = {"timestamp": utc_string(start), "duration": duration / 1000, "data": {"app": app, "title": ""}}
        query = urlencode({"start": utc_string(start), "end": utc_string(start + duration + 1)})
        existing = aw_request(url + "/events?" + query)
        timestamp = datetime.fromisoformat(event["timestamp"])
        if not any(
            datetime.fromisoformat(item["timestamp"]) == timestamp
            and round(item["duration"] * 1000) == duration
            and item["data"] == event["data"]
            for item in existing
        ):
            aw_request(url + "/events", "POST", [event])
        with db:
            db.execute("UPDATE sessions SET published = 1 WHERE rowid = ?", (rowid,))


def union_ms(intervals):
    total = 0
    previous_end = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, previous_end))
        previous_end = max(previous_end, end)
    return total


def report(root, db):
    import io

    rows = db.execute("SELECT day, device, app, start_ms, duration_ms FROM sessions ORDER BY day").fetchall()
    groups = {}
    for day, device, app, start, duration in rows:
        week = date.fromisoformat(day).isocalendar()
        for period in (("daily", day), ("weekly", f"{week.year}-W{week.week:02d}")):
            groups.setdefault(period, []).append((device, app, start, duration))
    for (period, name), events in groups.items():
        by_device_app = {}
        for device, app, _, duration in events:
            by_device_app[device, app] = by_device_app.get((device, app), 0) + duration
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["metric", "device", "app", "seconds"])
        for (device, app), duration in sorted(by_device_app.items()):
            # Device names and package identifiers may be interpreted as spreadsheet formulas.
            safe_app = "'" + app if app.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else app
            writer.writerow(["device_app", device, safe_app, duration / 1000])
        writer.writerow(["all_devices_union", "", "", union_ms((start, start + ms) for _, _, start, ms in events) / 1000])
        atomic_write(root / "reports" / period / f"{name}.csv", output.getvalue())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("SCREENTIME_ROOT", "screenTime")))
    parser.add_argument("--timezone", default=os.environ.get("SCREENTIME_TIMEZONE", "Asia/Shanghai"))
    parser.add_argument("--aw-url", default=os.environ.get("AW_URL"))
    parser.add_argument("--watch", type=int, metavar="SECONDS")
    parser.add_argument("--republish", action="store_true", help="reconcile all stored events with ActivityWatch")
    args = parser.parse_args()
    if args.watch is not None and args.watch <= 0:
        parser.error("--watch must be positive")
    if args.republish and not args.aw_url:
        parser.error("--republish requires --aw-url")
    ZoneInfo(args.timezone)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    root = args.root.resolve()
    state = root / "state"
    (state / "incoming").mkdir(parents=True, exist_ok=True)
    with (state / "processor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = open_db(root)
        try:
            if args.republish:
                with db:
                    db.execute("UPDATE sessions SET published = 0")
            while True:
                failures = scan(root, db, args.timezone)
                report(root, db)
                if args.aw_url:
                    try:
                        publish(db, args.aw_url)
                    except (OSError, ValueError) as error:
                        LOG.error("ActivityWatch publishing will retry: %s", error)
                        failures += 1
                if args.watch is None:
                    return int(bool(failures))
                time.sleep(args.watch)
        finally:
            db.close()


if __name__ == "__main__":
    raise SystemExit(main())
