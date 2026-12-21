from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from moto import mock_aws

from tallybox.store import ReceiptStore

TABLE = "tallybox-test"
BUCKET = "tallybox-test-receipts"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200


@pytest.fixture(autouse=True)
def aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": "eu-west-1",
        "AWS_REGION": "eu-west-1",
        "TALLYBOX_TABLE": TABLE,
        "TALLYBOX_BUCKET": BUCKET,
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def aws() -> Iterator[SimpleNamespace]:
    with mock_aws():
        ddb = boto3.resource("dynamodb")
        table = ddb.create_table(
            TableName=TABLE,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK", "GSI1PK", "GSI1SK")],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "GSI1",
                    "KeySchema": [
                        {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                        {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
        sqs = boto3.client("sqs")
        queue = sqs.create_queue(QueueName="tallybox-imports")["QueueUrl"]
        yield SimpleNamespace(table=table, store=ReceiptStore(table), s3=s3, sqs=sqs, queue=queue)


def reply(
    payload: dict[str, Any] | str, stop_reason: str = "end_turn", model: str = "anthropic.claude-opus-5-5"
) -> Any:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(stop_reason=stop_reason, model=model, content=[SimpleNamespace(type="text", text=text)])


class FakeClient:
    """Stands in for AnthropicBedrockMantle: records requests, returns queued replies."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        return self.replies.pop(0)


GOOD = {
    "is_receipt": True,
    "merchant": "Café Lumen",
    "purchase_date": "2026-11-04",
    "currency": "eur",
    "total": "23.40",
    "tax": "3.90",
    "category": "meals",
    "line_items": [{"description": "Lunch menu", "amount": "19.50"}, {"description": "Coffee", "amount": "3.90"}],
    "confidence": 0.95,
}
