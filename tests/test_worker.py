from __future__ import annotations

import io
import json
import threading
import zipfile
from types import SimpleNamespace

from tallybox import worker

from .conftest import BUCKET, JPEG, PNG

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

    def once(body: str, s3: object, store: object) -> list[str]:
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
