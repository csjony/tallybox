"""Bulk import worker for EC2.

A zip of receipt photos can be gigabytes and take longer than Lambda's 15 minutes to unpack,
so it runs on EC2 instances in an Auto Scaling group that grows with the SQS queue and
shrinks to zero when it is empty. Each image is written to receipts/<user>/..., where the
normal upload Lambda reads it, so there is one extraction path.

The worker extends the message's visibility while it works and deletes a message only after the
job is done. On SIGTERM (scale-in or Spot interruption) it stops between two files and puts the
message back for the next worker. That one starts over, and because a file's receipt id comes from
the import and its place in the zip, nothing is added twice.
"""

from __future__ import annotations

import json
import logging
import re
import signal
import tempfile
import threading
import time
import urllib.parse
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from tallybox.images import sniff_media_type
from tallybox.models import Status
from tallybox.store import ReceiptStore, finish_import

log = logging.getLogger("tallybox.worker")

IMPORT_KEY = re.compile(r"^imports/(?P<user>[A-Za-z0-9-]{1,64})/(?P<iid>\d{8}T\d{6}-[0-9a-f]{8})\.zip$")
EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
MAX_FILES = 2000
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024**3
MAX_RATIO = 200  # uncompressed / compressed, to refuse zip bombs


@dataclass
class ImportResult:
    added: int = 0
    skipped: list[str] = field(default_factory=list)


class Interrupted(Exception):
    """This instance is going away; the import goes back to the queue."""


def receipt_id_for(import_id: str, index: int) -> str:
    """The same file of the same import always gets the same id."""
    return f"{import_id[:15]}-{import_id[-4:]}{index:04x}"


def add_receipt(rid: str, user: str, bucket: str, data: bytes, media: str, s3: Any, store: ReceiptStore) -> None:
    key = f"receipts/{user}/{rid}.{EXTENSIONS[media]}"
    try:
        store.create_pending(user, rid, key, source="import")
    except store.table.meta.client.exceptions.ConditionalCheckFailedException:
        # An earlier, interrupted try got this far. Only its upload may be missing.
        known = store.get(user, rid) or {}
        if known.get("status") != Status.UPLOADED.value or "processing_etag" in known:
            return
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType=media)


def unpack(
    zip_path: str, user: str, import_id: str, bucket: str, s3: Any, store: ReceiptStore, stop: threading.Event
) -> ImportResult:
    result = ImportResult()
    with zipfile.ZipFile(zip_path) as archive:
        entries = [e for e in archive.infolist() if not e.is_dir()]
        if len(entries) > MAX_FILES:
            raise ValueError(f"the zip has {len(entries)} files; the limit is {MAX_FILES}")
        total = sum(e.file_size for e in entries)
        if total > MAX_TOTAL_BYTES:
            raise ValueError("the zip unpacks to more than 8 GB")
        for index, entry in enumerate(entries):
            if stop.is_set():
                raise Interrupted(import_id)
            name = PurePosixPath(entry.filename).name
            if name.startswith(".") or "__MACOSX" in entry.filename:
                continue
            if entry.file_size > MAX_FILE_BYTES:
                result.skipped.append(f"{name}: larger than 10 MB")
                continue
            if entry.compress_size and entry.file_size / entry.compress_size > MAX_RATIO:
                result.skipped.append(f"{name}: compressed suspiciously well")
                continue
            try:
                data = archive.read(entry)
            except (RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error, EOFError):
                result.skipped.append(f"{name}: can't be read (damaged or password-protected)")
                continue
            media = sniff_media_type(data)
            if media is None:
                result.skipped.append(f"{name}: not an image")
                continue
            add_receipt(receipt_id_for(import_id, index), user, bucket, data, media, s3, store)
            result.added += 1
    return result


class Heartbeat:
    """Keeps a message invisible to other workers while a long job runs."""

    def __init__(self, sqs: Any, queue_url: str, receipt_handle: str, every: int = 60, extend_to: int = 180) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(sqs, queue_url, receipt_handle, every, extend_to), daemon=True
        )

    def _run(self, sqs: Any, queue_url: str, handle: str, every: int, extend_to: int) -> None:
        while not self._stop.wait(every):
            try:
                sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=handle, VisibilityTimeout=extend_to)
            except Exception:  # one failed call must not end the heartbeat; the next is a minute away
                log.exception("could not extend the message")

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def handle_message(body: str, s3: Any, store: ReceiptStore, stop: threading.Event | None = None) -> list[str]:
    """Process one SQS message (an S3 event notification). Returns the import ids handled."""
    event = json.loads(body)
    done: list[str] = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        m = IMPORT_KEY.match(key)
        if not m:
            log.warning("ignoring %s", key)
            continue
        user, import_id = m["user"], m["iid"]
        with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
            s3.download_file(bucket, key, tmp.name)
            try:
                result = unpack(tmp.name, user, import_id, bucket, s3, store, stop or threading.Event())
            except (zipfile.BadZipFile, ValueError) as e:
                finish_import(store, user, import_id, 0, [str(e)], "FAILED")
                done.append(import_id)
                continue
        finish_import(store, user, import_id, result.added, result.skipped, "DONE")
        s3.delete_object(Bucket=bucket, Key=key)
        log.info("import %s: %d added, %d skipped", import_id, result.added, len(result.skipped))
        done.append(import_id)
    return done


def run(queue_url: str, sqs: Any, s3: Any, store: ReceiptStore, stop: threading.Event) -> None:
    while not stop.is_set():
        res = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=20, VisibilityTimeout=180)
        for msg in res.get("Messages", []):
            try:
                with Heartbeat(sqs, queue_url, msg["ReceiptHandle"]):
                    handle_message(msg["Body"], s3, store, stop)
            except Interrupted as e:
                log.info("import %s goes back to the queue", e)
                sqs.change_message_visibility(
                    QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"], VisibilityTimeout=0
                )
                return
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])


def main() -> None:  # pragma: no cover - started by systemd on the instance
    import os

    import boto3

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    store = ReceiptStore(boto3.resource("dynamodb").Table(os.environ["TALLYBOX_TABLE"]))
    log.info("worker started")
    while not stop.is_set():
        try:
            run(os.environ["TALLYBOX_IMPORT_QUEUE_URL"], boto3.client("sqs"), boto3.client("s3"), store, stop)
        except Exception:
            log.exception("worker loop failed; retrying in 10s")
            time.sleep(10)
    log.info("worker stopped")


if __name__ == "__main__":  # pragma: no cover
    main()
