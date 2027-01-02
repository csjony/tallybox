"""Builds the demo page from a real run of the receipt pipeline on mocked AWS.

S3 and DynamoDB are moto's in-memory stand-ins and the model's readings are written out
below, so nothing needs an AWS account or a Bedrock model. Everything after the reading
is the app's own code: the S3-triggered processing, the review checks, the DynamoDB
records, a person's correction with optimistic locking, and the monthly report.

    python demo/build.py <out dir>
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
from moto import mock_aws
from PIL import Image

from tallybox.extract import Extractor
from tallybox.models import CATEGORIES, Correction, Extraction, review_reasons
from tallybox.process import process_object
from tallybox.store import ReceiptStore, StaleUpdate, month_report, new_receipt_id

HERE = Path(__file__).parent
TABLE, BUCKET, USER = "tallybox-demo", "tallybox-demo-receipts", "demo-user"
REVIEW_BELOW = 0.8
_photo = BytesIO()
Image.new("RGB", (300, 400), "white").save(_photo, "JPEG")
JPEG = _photo.getvalue()  # the drawn receipts are on the page; the scripted model doesn't look
TODAY = datetime.now(UTC).date()


def day(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


# What the model returns for each photo (made-up receipts). The label says what the photo was.
READINGS: list[tuple[str, dict[str, Any] | str]] = [
    (
        "Lunch with a client",
        {
            "is_receipt": True,
            "merchant": "Café Lindner",
            "purchase_date": day(3),
            "currency": "eur",
            "total": "38.40",
            "tax": "6.13",
            "category": "meals",
            "confidence": 0.96,
            "line_items": [
                {"description": "Lunch menu", "amount": "31.80"},
                {"description": "Water", "amount": "6.60"},
            ],
        },
    ),
    (
        "Train ticket",
        {
            "is_receipt": True,
            "merchant": "Rheinland Express",
            "purchase_date": day(5),
            "currency": "EUR",
            "total": "89.90",
            "tax": "5.88",
            "category": "travel",
            "confidence": 0.93,
            "line_items": [],
        },
    ),
    (
        "Faded hotel receipt",
        {
            "is_receipt": True,
            "merchant": "Hotel Adler",
            "purchase_date": day(6),
            "currency": "EUR",
            "total": "142.00",
            "tax": "9.29",
            "category": "lodging",
            "confidence": 0.62,
            "line_items": [],
        },
    ),
    (
        "Office supplies, misread total",
        {
            "is_receipt": True,
            "merchant": "Papeterie Nord",
            "purchase_date": day(2),
            "currency": "EUR",
            "total": "4.50",
            "tax": "7.18",
            "category": "office",
            "confidence": 0.88,
            "line_items": [
                {"description": "Printer paper", "amount": "29.90"},
                {"description": "Pens", "amount": "15.10"},
            ],
        },
    ),
    (
        "Software subscription",
        {
            "is_receipt": True,
            "merchant": "Designly",
            "purchase_date": day(-29),
            "currency": "USD",
            "total": "29.00",
            "tax": "0",
            "category": "software",
            "confidence": 0.91,
            "line_items": [],
        },
    ),
    ("A photo of a cat", {"is_receipt": False, "confidence": 0.99}),
    (
        "Taxi to the airport",
        {
            "is_receipt": True,
            "merchant": "Taxi Berger",
            "purchase_date": day(8),
            "currency": "EUR",
            "total": "34.60",
            "tax": "2.26",
            "category": "transport",
            "confidence": 0.95,
            "line_items": [],
        },
    ),
    (
        "Team dinner",
        {
            "is_receipt": True,
            "merchant": "Trattoria Sole",
            "purchase_date": day(9),
            "currency": "EUR",
            "total": "186.50",
            "tax": "29.78",
            "category": "meals",
            "confidence": 0.9,
            "line_items": [
                {"description": "Dinner", "amount": "156.00"},
                {"description": "Drinks", "amount": "30.50"},
            ],
        },
    ),
    (
        "Conference ticket",
        {
            "is_receipt": True,
            "merchant": "DevConf Europe",
            "purchase_date": day(12),
            "currency": "USD",
            "total": "349.00",
            "tax": "0",
            "category": "other",
            "confidence": 0.97,
            "line_items": [{"description": "Early-bird pass", "amount": "349.00"}],
        },
    ),
    (
        "Blurry coffee receipt",
        {
            "is_receipt": True,
            "merchant": "Kaffeehaus Mitte",
            "purchase_date": None,
            "currency": "EUR",
            "total": "7.80",
            "tax": "1.25",
            "category": "meals",
            "confidence": 0.84,
            "line_items": [],
        },
    ),
    (
        "Flight to the client",
        {
            "is_receipt": True,
            "merchant": "Nordwind Air",
            "purchase_date": day(11),
            "currency": "EUR",
            "total": "212.40",
            "tax": "0",
            "category": "travel",
            "confidence": 0.98,
            "line_items": [],
        },
    ),
    (
        "Airport parking",
        {
            "is_receipt": True,
            "merchant": "Parkhaus Terminal 2",
            "purchase_date": day(11),
            "currency": "EUR",
            "total": "18.00",
            "tax": "2.87",
            "category": "transport",
            "confidence": 0.94,
            "line_items": [],
        },
    ),
]

# What is printed on each photo, where it says more than the reading or something else (for the
# drawn receipts on the demo page). The model misread four of them; a person can see why.
PRINTED: dict[str, dict[str, Any]] = {
    "Lunch with a client": {
        "place": "Lindenstraße 12, Berlin",
        "time": "13:24",
        "line_items": [
            {"description": "2 x Lunch menu", "amount": "31.80"},
            {"description": "1 x Water 0.75 l", "amount": "6.60"},
        ],
    },
    "Train ticket": {
        "place": "Köln to Berlin, 2nd class",
        "time": "08:47",
        "line_items": [
            {"description": "Flex fare", "amount": "84.90"},
            {"description": "Seat reservation", "amount": "5.00"},
        ],
    },
    "Faded hotel receipt": {
        "place": "Marktplatz 3, Köln",
        "time": "10:05",
        "faded": True,
        "total": "148.00",
        "tax": "9.68",
        "line_items": [
            {"description": "1 night, single", "amount": "132.00"},
            {"description": "Breakfast", "amount": "16.00"},
        ],
    },
    "Office supplies, misread total": {
        "place": "Nordallee 41, Hamburg",
        "time": "16:12",
        "total": "45.00",
        "crease": True,
    },
    "Software subscription": {
        "place": "Invoice 2214",
        "purchase_date": day(2),
        "next_date": day(-29),
        "line_items": [{"description": "Team plan, monthly", "amount": "29.00"}],
    },
    "A photo of a cat": {"cat": True},
    "Taxi to the airport": {
        "place": "Berlin, car 118",
        "time": "05:52",
        "line_items": [{"description": "21.4 km", "amount": "34.60"}],
    },
    "Team dinner": {
        "place": "Via Roma 8, Milano",
        "time": "20:40",
        "line_items": [
            {"description": "6 x Dinner", "amount": "156.00"},
            {"description": "Drinks", "amount": "30.50"},
        ],
    },
    "Conference ticket": {"place": "Order 88120"},
    "Blurry coffee receipt": {
        "place": "Torstraße 90, Berlin",
        "time": "09:16",
        "purchase_date": day(4),
        "blurry": True,
        "line_items": [
            {"description": "2 x Cappuccino", "amount": "5.80"},
            {"description": "1 x Croissant", "amount": "2.00"},
        ],
    },
    "Flight to the client": {
        "place": "Berlin to Milano",
        "time": "07:20",
        "line_items": [{"description": "Economy, 1 bag", "amount": "212.40"}],
    },
    "Airport parking": {
        "place": "Entry 06:31",
        "time": "19:02",
        "line_items": [{"description": "1 day", "amount": "18.00"}],
    },
}


def reply(payload: dict[str, Any] | str) -> Any:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        stop_reason="end_turn", model="anthropic.claude-opus-5-5", content=[SimpleNamespace(type="text", text=text)]
    )


class ScriptedModel:
    """Stands in for Claude on Bedrock: returns the readings above, in order."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = replies
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **_: self.replies.pop(0)))


def terraform_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for tf in sorted((HERE.parent / "infra" / "terraform").glob("*.tf")):
        for kind in re.findall(r'^resource "(aws_[a-z0-9_]+)"', tf.read_text(), flags=re.M):
            group = kind.split("_")[1]
            counts[group] = counts.get(group, 0) + 1
    names = {
        "s3": "S3",
        "iam": "IAM",
        "cloudwatch": "CloudWatch",
        "lambda": "Lambda",
        "sqs": "SQS",
        "apigatewayv2": "API Gateway",
        "autoscaling": "EC2 Auto Scaling",
        "kms": "KMS",
        "sns": "SNS",
        "cognito": "Cognito",
        "dynamodb": "DynamoDB",
        "cloudtrail": "CloudTrail",
        "launch": "EC2",
        "security": "EC2",
        "s3_object": "S3",
    }
    merged: dict[str, int] = {}
    for group, n in counts.items():
        merged[names.get(group, group)] = merged.get(names.get(group, group), 0) + n
    return dict(sorted(merged.items(), key=lambda kv: -kv[1]))


def plain(v: Any) -> Any:
    """DynamoDB values (Decimal, sets) as JSON."""
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list | tuple | set):
        return [plain(x) for x in v]
    return v


def check_cases() -> list[dict[str, Any]]:
    """The review checks on readings and variants, from the Python code, so the page can
    prove its JavaScript copy of them (used while a person edits) gives the same reasons."""
    cases: list[dict[str, Any]] = []
    base = dict(READINGS[3][1])  # type: ignore[arg-type]
    variants: list[dict[str, Any]] = [r for _, r in READINGS if isinstance(r, dict) and r.get("is_receipt")]
    variants += [
        base | {"total": "45.00"},
        base | {"total": "45.00", "tax": "0"},
        base | {"total": "-1"},
        base | {"merchant": ""},
        base | {"confidence": 0.79, "purchase_date": day(-1)},
        base | {"line_items": [], "tax": None},
    ]
    for v in variants:
        x = Extraction.model_validate(v)
        cases.append({"reading": json.loads(x.model_dump_json()), "reasons": review_reasons(x, TODAY, REVIEW_BELOW)})
    return cases


def main(out: Path) -> None:
    receipts: list[dict[str, Any]] = []
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="eu-west-1")
        tbl = ddb.create_table(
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
        s3 = boto3.client("s3", region_name="eu-west-1")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
        store = ReceiptStore(tbl)
        extractor = Extractor(ScriptedModel([reply(r) for _, r in READINGS]), "anthropic.claude-opus-5-5", REVIEW_BELOW)

        ids: dict[str, str] = {}
        for i, (label, reading) in enumerate(READINGS):
            rid = new_receipt_id(datetime.now(UTC) + timedelta(seconds=i))
            key = f"receipts/{USER}/{rid}.jpg"
            store.create_pending(USER, rid, key)
            s3.put_object(Bucket=BUCKET, Key=key, Body=JPEG)
            etag = s3.head_object(Bucket=BUCKET, Key=key)["ETag"]
            first = process_object(store, s3, extractor, BUCKET, key, etag, 10 * 1024 * 1024)
            again = process_object(store, s3, extractor, BUCKET, key, etag, 10 * 1024 * 1024)
            assert again == "duplicate"  # S3 can deliver an event twice; the second is ignored
            ids[label] = rid
            item = store.get(USER, rid) or {}
            printed = (reading if isinstance(reading, dict) else {}) | PRINTED.get(label, {})
            receipts.append(
                {
                    "label": label,
                    "id": rid,
                    "key": key,
                    "item": plain({k: v for k, v in item.items() if k not in ("PK", "SK", "GSI1PK", "GSI1SK")}),
                    "printed": plain(printed),
                    "trace": [
                        "POST /receipts: a presigned S3 POST, at most 10 MB, images only",
                        f"S3 stored {key} ({len(JPEG)} bytes)",
                        f"ObjectCreated: the extract Lambda claimed it for ETag {etag.strip(chr(34))[:8]}… ({first})",
                        "The same S3 event again: ignored as a duplicate",
                        "Claude on Bedrock returned the reading as structured output",
                        f"DynamoDB: {item.get('status')}, version {item.get('version')}",
                    ],
                }
            )

        # A person fixes the misread total. A second tab still holding the old version is refused.
        rid = ids["Office supplies, misread total"]
        before = store.get(USER, rid) or {}
        fixed = store.apply_correction(USER, rid, Correction(total="45.00"), int(before["version"]))
        try:
            store.apply_correction(USER, rid, Correction(total="40.00"), int(before["version"]))
            stale = "accepted (unexpected)"
        except StaleUpdate:
            stale = "409"
        assert stale == "409"
        review = {"id": rid, "before_version": int(before["version"]), "after": plain(fixed)}
        report_after = month_report([i for i in tbl.scan()["Items"] if str(i["SK"]).startswith("RECEIPT#")])

    data = {
        "when": datetime.now(UTC).isoformat(timespec="seconds"),
        "today": TODAY.isoformat(),
        "review_below": REVIEW_BELOW,
        "categories": list(CATEGORIES),
        "receipts": receipts,
        "review": review,
        "report_after_review": report_after,
        "checks": check_cases(),
        "terraform": terraform_counts(),
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "data.json").write_text(json.dumps(data, ensure_ascii=False))
    for name in ("index.html", "app.js", "desk.css"):
        shutil.copy(HERE / name, out / name)
    shutil.copytree(HERE / "fonts", out / "fonts", dirs_exist_ok=True)
    print(f"wrote {out}: {len(receipts)} receipts, {len(data['checks'])} check cases")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "site"))
