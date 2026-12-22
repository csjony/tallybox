"""Builds the demo page from a real run of the receipt pipeline on mocked AWS.

S3 and DynamoDB are moto's in-memory stand-ins and the model's readings are written out
below, so nothing needs an AWS account or a Bedrock model. Everything after the reading
is the app's own code: the S3-triggered processing, the review checks, the DynamoDB
records, a person's correction with optimistic locking, and the monthly report.

    python demo/build.py <out dir>
"""

from __future__ import annotations

import html
import json
import re
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
from moto import mock_aws

from tallybox.extract import Extractor
from tallybox.models import Correction
from tallybox.process import process_object
from tallybox.store import ReceiptStore, StaleUpdate, month_report, new_receipt_id

HERE = Path(__file__).parent
TABLE, BUCKET, USER = "tallybox-demo", "tallybox-demo-receipts", "demo-user"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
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
            "line_items": [{"description": "Two lunch menus", "amount": "32.27"}],
        },
    ),
    (
        "Train ticket",
        {
            "is_receipt": True,
            "merchant": "Deutsche Bahn",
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
            "tax": "7.20",
            "category": "office",
            "confidence": 0.88,
            "line_items": [
                {"description": "Printer paper", "amount": "24.90"},
                {"description": "Pens", "amount": "12.80"},
            ],
        },
    ),
    (
        "Software subscription",
        {
            "is_receipt": True,
            "merchant": "Designly",
            "purchase_date": day(-30),
            "currency": "USD",
            "total": "29.00",
            "tax": "0",
            "category": "software",
            "confidence": 0.91,
            "line_items": [],
        },
    ),
    ("A photo of a cat", {"is_receipt": False, "confidence": 0.99}),
]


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


def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def table(head: list[str], rows: list[list[str]]) -> str:
    th = "".join(f"<th>{h}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"


def badge(status: str) -> str:
    return f"<span class='st st-{status.lower()}'>{status.replace('_', ' ').lower()}</span>"


def terraform_resources() -> str:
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
    ordered = sorted(merged.items(), key=lambda kv: -kv[1])
    chips = "".join(f"<span class='chip'>{esc(k)} · {n}</span>" for k, n in ordered)
    return f"<p class='muted'>{sum(merged.values())} resources in Terraform:</p><div class='chips'>{chips}</div>"


def main(out: Path) -> None:
    rows: list[list[str]] = []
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
        extractor = Extractor(ScriptedModel([reply(r) for _, r in READINGS]), "anthropic.claude-opus-5-5", 0.8)

        ids: dict[str, str] = {}
        for i, (label, _) in enumerate(READINGS):
            rid = new_receipt_id(datetime.now(UTC) + timedelta(seconds=i))
            key = f"receipts/{USER}/{rid}.jpg"
            store.create_pending(USER, rid, key)
            s3.put_object(Bucket=BUCKET, Key=key, Body=JPEG)
            etag = s3.head_object(Bucket=BUCKET, Key=key)["ETag"]
            process_object(store, s3, extractor, BUCKET, key, etag, 10 * 1024 * 1024)
            again = process_object(store, s3, extractor, BUCKET, key, etag, 10 * 1024 * 1024)
            assert again == "duplicate"  # S3 can deliver an event twice; the second is ignored
            ids[label] = rid
            item = store.get(USER, rid) or {}
            reasons = item.get("review_reasons") or []
            amount = f"{esc(item.get('total'))} {esc(item.get('currency'))}" if item.get("total") else "&ndash;"
            rows.append(
                [
                    esc(label),
                    esc(item.get("merchant")) or "&ndash;",
                    amount,
                    badge(item["status"]),
                    esc("; ".join(reasons)),
                ]
            )

        # A person fixes the misread total. A second tab still holding the old version is refused.
        rid = ids["Office supplies, misread total"]
        before = store.get(USER, rid) or {}
        fixed = store.apply_correction(USER, rid, Correction(total="45.00"), int(before["version"]))
        try:
            store.apply_correction(USER, rid, Correction(total="40.00"), int(before["version"]))
            stale = "accepted (unexpected)"
        except StaleUpdate:
            stale = "refused: the receipt changed since that tab loaded it"
        review = (
            f'PATCH /receipts/{rid}  If-Match: {before["version"]}  {{"total": "45.00"}}\n'
            f"  → {fixed['status']}, total {fixed['total']}, version {fixed['version']}\n\n"
            f'same PATCH from a second tab, still If-Match: {before["version"]}  {{"total": "40.00"}}\n'
            f"  → 412 Precondition Failed, {stale}"
        )
        receipts = [i for i in tbl.scan()["Items"] if str(i["SK"]).startswith("RECEIPT#")]
        report = month_report(receipts)

    page = (HERE / "index.html").read_text()
    page = page.replace("{{RUN}}", table(["Photo", "Merchant read", "Total", "Result", "Why"], rows))
    page = page.replace("{{REVIEW}}", f"<pre class='term'>{esc(review)}</pre>")
    page = page.replace("{{REPORT}}", f"<pre class='term'>{esc(json.dumps(report, indent=2))}</pre>")
    page = page.replace("{{TERRAFORM}}", terraform_resources())
    page = page.replace("{{WHEN}}", datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"))
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(page)
    shutil.copy(HERE / "demo.css", out / "demo.css")
    print(f"wrote {out / 'index.html'}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "site"))
