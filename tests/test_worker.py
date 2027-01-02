from __future__ import annotations

import io
import json
import threading
import zipfile
from types import SimpleNamespace

from tallybox import worker
from tallybox.extract import Extractor
from tallybox.process import process_object

from .conftest import BUCKET, GOOD, JPEG, PNG, FakeClient, reply

USER = "user-1"
IID = "20270104T100000-0000abcd"
KEY = f"imports/{USER}/{IID}.zip"


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _event(key: str = KEY) -> str:
    return json.dumps({"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": key}}}]})


def _start(aws: SimpleNamespace, data: bytes) -> None:
    worker_store = aws.store
    from tallybox.store import create_import

    create_import(worker_store, USER, IID, KEY)
    aws.s3.put_object(Bucket=BUCKET, Key=KEY, Body=data)


def test_import_fans_out_images_to_the_upload_path(aws: SimpleNamespace) -> None:
    _start(
        aws,
        _zip(
            {
                "march/a.jpg": JPEG,
                "march/b.png": PNG,
                "notes.txt": b"not an image",
                "__MACOSX/._a.jpg": b"junk",
                "big.jpg": JPEG + b"\x00" * (11 * 1024 * 1024),
            }
        ),
    )
    assert worker.handle_message(_event(), aws.s3, aws.store) == [IID]

    keys = [o["Key"] for o in aws.s3.list_objects_v2(Bucket=BUCKET, Prefix=f"receipts/{USER}/")["Contents"]]
    assert sorted(k.rsplit(".", 1)[1] for k in keys) == ["jpg", "png"]
    job = aws.table.get_item(Key={"PK": f"USER#{USER}", "SK": f"IMPORT#{IID}"})["Item"]
    assert job["status"] == "DONE"
    assert job["added"] == 2
    assert job["skipped"] == 2
    assert any("larger than 10 MB" in s for s in job["skipped_files"])
    assert "Contents" not in aws.s3.list_objects_v2(Bucket=BUCKET, Prefix="imports/")  # zip removed


def test_bad_zip_marks_the_import_failed(aws: SimpleNamespace) -> None:
    _start(aws, b"this is not a zip")
    worker.handle_message(_event(), aws.s3, aws.store)
    job = aws.table.get_item(Key={"PK": f"USER#{USER}", "SK": f"IMPORT#{IID}"})["Item"]
    assert job["status"] == "FAILED"


def test_zip_bomb_entries_are_skipped(aws: SimpleNamespace) -> None:
    _start(aws, _zip({"bomb.jpg": JPEG + b"\x00" * (5 * 1024 * 1024)}))
    worker.handle_message(_event(), aws.s3, aws.store)
    job = aws.table.get_item(Key={"PK": f"USER#{USER}", "SK": f"IMPORT#{IID}"})["Item"]
    assert job["added"] == 0
    assert "compressed suspiciously well" in job["skipped_files"][0]


def test_run_deletes_the_message_after_the_job(aws: SimpleNamespace) -> None:
    _start(aws, _zip({"a.jpg": JPEG}))
    aws.sqs.send_message(QueueUrl=aws.queue, MessageBody=_event())
    stop = threading.Event()
    original = worker.handle_message

    def once(body: str, s3: object, store: object, stop_: object) -> list[str]:
        stop.set()
        return original(body, s3, store)  # type: ignore[arg-type]

    worker.handle_message = once  # type: ignore[assignment]
    try:
        worker.run(aws.queue, aws.sqs, aws.s3, aws.store, stop)
    finally:
        worker.handle_message = original  # type: ignore[assignment]
    left = aws.sqs.get_queue_attributes(
        QueueUrl=aws.queue, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"]
    )
    assert left["Attributes"] == {"ApproximateNumberOfMessages": "0", "ApproximateNumberOfMessagesNotVisible": "0"}


def test_ignores_events_for_other_keys(aws: SimpleNamespace) -> None:
    assert worker.handle_message(_event("receipts/x/y.jpg"), aws.s3, aws.store) == []


def _receipts(aws: SimpleNamespace) -> list[str]:
    return sorted(
        o["Key"] for o in aws.s3.list_objects_v2(Bucket=BUCKET, Prefix=f"receipts/{USER}/").get("Contents", [])
    )


def test_an_interrupted_import_starts_over_without_adding_anything_twice(aws: SimpleNamespace) -> None:
    """Spot instances are taken away mid-zip. The next worker used to add the first files again,
    as new expenses."""
    _start(aws, _zip({f"{n}.jpg": JPEG for n in "abc"}))
    aws.sqs.send_message(QueueUrl=aws.queue, MessageBody=_event())
    stop = threading.Event()

    class TakenAway:
        """S3 until the second upload, when the notice comes."""

        def __getattr__(self, name: str) -> object:
            return getattr(aws.s3, name)

        def put_object(self, **kwargs: object) -> object:
            if len(_receipts(aws)) == 1:
                stop.set()
            return aws.s3.put_object(**kwargs)

    worker.run(aws.queue, aws.sqs, TakenAway(), aws.store, stop)
    first = _receipts(aws)
    assert len(first) == 2

    # One of them has already been read by the time the zip comes back.
    etag = aws.s3.head_object(Bucket=BUCKET, Key=first[0])["ETag"]
    process_object(aws.store, aws.s3, Extractor(FakeClient(reply(GOOD)), "m", 0.8), BUCKET, first[0], etag, 10_000_000)

    [message] = aws.sqs.receive_message(QueueUrl=aws.queue)["Messages"]  # at once, not after the timeout
    assert worker.handle_message(message["Body"], aws.s3, aws.store) == [IID]
    assert _receipts(aws)[:2] == first
    assert len(_receipts(aws)) == 3
    assert aws.s3.head_object(Bucket=BUCKET, Key=first[0])["ETag"] == etag  # not uploaded, so not read, again
    job = aws.table.get_item(Key={"PK": f"USER#{USER}", "SK": f"IMPORT#{IID}"})["Item"]
    assert (job["status"], job["added"]) == ("DONE", 3)


def test_a_file_that_cannot_be_read_does_not_stop_the_others(aws: SimpleNamespace) -> None:
    data = bytearray(_zip({"broken.jpg": JPEG, "good.png": PNG}))
    at = data.index(b"broken.jpg") + len("broken.jpg") + 5
    data[at : at + 40] = b"\xff" * 40
    _start(aws, bytes(data))
    worker.handle_message(_event(), aws.s3, aws.store)
    job = aws.table.get_item(Key={"PK": f"USER#{USER}", "SK": f"IMPORT#{IID}"})["Item"]
    assert (job["status"], job["added"]) == ("DONE", 1)
    assert job["skipped_files"] == ["broken.jpg: can't be read (damaged or password-protected)"]


def test_one_failed_heartbeat_does_not_end_it() -> None:
    beats: list[int] = []

    class Sqs:
        def change_message_visibility(self, **_: object) -> None:
            beats.append(1)
            if len(beats) == 1:
                raise ConnectionError("blip")

    beat = worker.Heartbeat(Sqs(), "q", "h")
    beat._thread = threading.Thread(target=beat._run, args=(Sqs(), "q", "h", 0.01, 180), daemon=True)  # type: ignore[arg-type]
    with beat:
        for _ in range(200):
            if len(beats) > 2:
                break
            threading.Event().wait(0.01)
    assert len(beats) > 2
