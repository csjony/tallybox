from types import SimpleNamespace

import pytest

from tallybox.extract import Extractor
from tallybox.process import ParsedKey, parse_key, process_object

from .conftest import BUCKET, GOOD, JPEG, FakeClient, reply

USER = "user-1"
RID = "20270104T101500-0a1b2c3d"
KEY = f"receipts/{USER}/{RID}.jpg"


def _upload(aws: SimpleNamespace, body: bytes = JPEG) -> str:
    aws.store.create_pending(USER, RID, KEY)
    etag: str = aws.s3.put_object(Bucket=BUCKET, Key=KEY, Body=body)["ETag"]
    return etag


def test_parse_key() -> None:
    assert parse_key(KEY) == ParsedKey("user-1", RID)
    assert parse_key("receipts/../etc/passwd") is None
    assert parse_key(f"imports/{USER}/{RID}.zip") is None


def test_upload_becomes_an_expense_record(aws: SimpleNamespace) -> None:
    etag = _upload(aws)
    ex = Extractor(FakeClient(reply(GOOD)), "m", 0.8)
    assert process_object(aws.store, aws.s3, ex, BUCKET, KEY, etag, 10_000_000) == "EXTRACTED"
    item = aws.store.get(USER, RID)
    assert item["merchant"] == "Café Lumen"
    assert str(item["total"]) == "23.40"
    assert item["GSI1PK"] == f"USER#{USER}#MONTH#2026-11"
    assert "expires_at" not in item  # no longer a pending upload
    assert item["version"] == 1


def test_the_same_event_twice_is_processed_once(aws: SimpleNamespace) -> None:
    etag = _upload(aws)
    client = FakeClient(reply(GOOD), reply(GOOD))
    ex = Extractor(client, "m", 0.8)
    process_object(aws.store, aws.s3, ex, BUCKET, KEY, etag, 10_000_000)
    assert process_object(aws.store, aws.s3, ex, BUCKET, KEY, etag, 10_000_000) == "duplicate"
    assert len(client.requests) == 1
    # A new upload under the same key has a new ETag and is read again.
    assert process_object(aws.store, aws.s3, ex, BUCKET, KEY, "new-etag", 10_000_000) == "EXTRACTED"


def test_failure_releases_the_claim_so_a_retry_works(aws: SimpleNamespace) -> None:
    etag = _upload(aws)

    class Broken(FakeClient):
        def _create(self, **kwargs: object) -> object:
            raise RuntimeError("bedrock throttled")

    with pytest.raises(RuntimeError):
        process_object(aws.store, aws.s3, Extractor(Broken(), "m", 0.8), BUCKET, KEY, etag, 10_000_000)
    assert aws.store.get(USER, RID)["status"] == "UPLOADED"
    ex = Extractor(FakeClient(reply(GOOD)), "m", 0.8)
    assert process_object(aws.store, aws.s3, ex, BUCKET, KEY, etag, 10_000_000) == "EXTRACTED"


def test_oversized_and_unexpected_objects(aws: SimpleNamespace) -> None:
    etag = _upload(aws, JPEG * 100)
    client = FakeClient()
    ex = Extractor(client, "m", 0.8)
    assert process_object(aws.store, aws.s3, ex, BUCKET, KEY, etag, 1000) == "FAILED"
    assert aws.store.get(USER, RID)["review_reasons"] == ["file is too large"]
    assert process_object(aws.store, aws.s3, ex, BUCKET, "receipts/x/notes.txt", "e", 1000) == "skipped"
    assert client.requests == []


def test_refusal_is_kept_for_review(aws: SimpleNamespace) -> None:
    etag = _upload(aws)
    ex = Extractor(FakeClient(reply("", "refusal")), "m", 0.8)
    assert process_object(aws.store, aws.s3, ex, BUCKET, KEY, etag, 10_000_000) == "NEEDS_REVIEW"
    assert aws.store.get(USER, RID)["review_reasons"] == ["the model declined to read this image"]
