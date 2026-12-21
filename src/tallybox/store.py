"""DynamoDB single-table storage.

Keys:
  PK  USER#<user>                    SK  RECEIPT#<receipt id>       one item per receipt
  GSI1PK USER#<user>#MONTH#<yyyy-mm> GSI1SK <purchase date>#<id>   receipts by month, for lists and reports

Receipt ids start with a UTC timestamp, so a user's receipts sort newest first by key alone.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key

from tallybox.models import Correction, Extraction, Status

UPLOAD_TTL_SECONDS = 24 * 3600
STATUS_UPDATE = "SET #s = :s, review_reasons = :r, updated_at = :now, version = version + :one REMOVE expires_at"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_receipt_id(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"{now:%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"


def _month_of(item: dict[str, Any]) -> str:
    day = item.get("purchase_date") or item["created_at"][:10]
    return str(day)[:7]


def _set_clause(fields: dict[str, Any]) -> tuple[str, dict[str, str], dict[str, Any]]:
    """SET a = :a, ... with every name escaped, since words like total and status are reserved."""
    names = {f"#{k}": k for k in fields}
    values = {f":{k}": v for k, v in fields.items()}
    return "SET " + ", ".join(f"#{k} = :{k}" for k in fields), names, values


@dataclass(frozen=True)
class StaleUpdate(Exception):
    receipt_id: str


class ReceiptStore:
    def __init__(self, table: Any) -> None:
        self.table = table  # a boto3 DynamoDB Table resource

    @staticmethod
    def key(user: str, receipt_id: str) -> dict[str, str]:
        return {"PK": f"USER#{user}", "SK": f"RECEIPT#{receipt_id}"}

    def create_pending(self, user: str, receipt_id: str, s3_key: str, source: str = "upload") -> dict[str, Any]:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        item: dict[str, Any] = {
            **self.key(user, receipt_id),
            "receipt_id": receipt_id,
            "user": user,
            "status": Status.UPLOADED.value,
            "s3_key": s3_key,
            "source": source,
            "created_at": now,
            "updated_at": now,
            "version": 0,
            # Upload links that are never used expire on their own (DynamoDB TTL).
            "expires_at": int(time.time()) + UPLOAD_TTL_SECONDS,
        }
        item["GSI1PK"] = f"USER#{user}#MONTH#{_month_of(item)}"
        item["GSI1SK"] = f"{now[:10]}#{receipt_id}"
        self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        return item

    def get(self, user: str, receipt_id: str) -> dict[str, Any] | None:
        res = self.table.get_item(Key=self.key(user, receipt_id))
        item: dict[str, Any] | None = res.get("Item")
        return item

    def claim_for_extraction(self, user: str, receipt_id: str, etag: str) -> bool:
        """Mark an uploaded object as being processed. False if this exact upload was already handled.

        S3 can deliver the same event twice; the condition makes the second delivery a no-op,
        while a new upload under the same key (a different ETag) is processed again.
        """
        try:
            self.table.update_item(
                Key=self.key(user, receipt_id),
                UpdateExpression="SET processing_etag = :e, updated_at = :now",
                ConditionExpression=(
                    "attribute_exists(PK) AND (attribute_not_exists(processing_etag) OR processing_etag <> :e)"
                ),
                ExpressionAttributeValues={":e": etag, ":now": datetime.now(UTC).isoformat(timespec="seconds")},
            )
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def save_extraction(self, user: str, receipt_id: str, x: Extraction, status: Status, reasons: list[str]) -> None:
        day = x.purchase_date.isoformat() if x.purchase_date else None
        current = self.get(user, receipt_id) or {}
        created = str(current.get("created_at", datetime.now(UTC).isoformat()))
        fields: dict[str, Any] = {
            "status": status.value,
            "merchant": x.merchant,
            "purchase_date": day,
            "currency": x.currency,
            "total": x.total,
            "tax": x.tax,
            "category": x.category,
            "line_items": [{"description": i.description, "amount": i.amount} for i in x.line_items],
            "confidence": Decimal(str(round(x.confidence, 3))),
            "review_reasons": reasons,
            "updated_at": _now(),
            "GSI1PK": f"USER#{user}#MONTH#{(day or created[:10])[:7]}",
            "GSI1SK": f"{day or created[:10]}#{receipt_id}",
        }
        expr, names, values = _set_clause(fields)
        self.table.update_item(
            Key=self.key(user, receipt_id),
            UpdateExpression=expr + ", #version = #version + :one REMOVE expires_at",
            ExpressionAttributeNames={**names, "#version": "version"},
            ExpressionAttributeValues={**values, ":one": 1},
        )

    def mark_failed(self, user: str, receipt_id: str, reason: str) -> None:
        self.table.update_item(
            Key=self.key(user, receipt_id),
            UpdateExpression=STATUS_UPDATE,
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":s": Status.FAILED.value,
                ":r": [reason],
                ":now": datetime.now(UTC).isoformat(timespec="seconds"),
                ":one": 1,
            },
        )

    def apply_correction(self, user: str, receipt_id: str, fix: Correction, expected_version: int) -> dict[str, Any]:
        """A person's review. Optimistic locking on version, so two tabs can't overwrite each other."""
        fields: dict[str, Any] = {"status": Status.REVIEWED.value, "updated_at": _now(), "review_reasons": []}
        for name in sorted(fix.model_fields_set):
            value = getattr(fix, name)
            fields[name] = value.isoformat() if hasattr(value, "isoformat") else value
        if fix.purchase_date is not None:
            day = fix.purchase_date.isoformat()
            fields["GSI1PK"] = f"USER#{user}#MONTH#{day[:7]}"
            fields["GSI1SK"] = f"{day}#{receipt_id}"
        expr, names, values = _set_clause(fields)
        try:
            res = self.table.update_item(
                Key=self.key(user, receipt_id),
                UpdateExpression=expr + ", #version = #version + :one",
                ConditionExpression="attribute_exists(PK) AND #version = :v AND #status IN (:ok0, :ok1, :ok2)",
                ExpressionAttributeNames={**names, "#version": "version"},
                ExpressionAttributeValues={
                    **values,
                    ":one": 1,
                    ":v": expected_version,
                    ":ok0": Status.EXTRACTED.value,
                    ":ok1": Status.NEEDS_REVIEW.value,
                    ":ok2": Status.REVIEWED.value,
                },
                ReturnValues="ALL_NEW",
            )
        except self.table.meta.client.exceptions.ConditionalCheckFailedException as e:
            raise StaleUpdate(receipt_id) from e
        item: dict[str, Any] = res["Attributes"]
        return item

    def list_month(self, user: str, month: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": "GSI1",
            "KeyConditionExpression": Key("GSI1PK").eq(f"USER#{user}#MONTH#{month}"),
            "ScanIndexForward": False,
        }
        while True:
            res = self.table.query(**kwargs)
            items += res["Items"]
            if "LastEvaluatedKey" not in res:
                return items
            kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]


def month_report(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals per currency and category. Only checked receipts count; the rest are listed by status."""
    totals: dict[str, dict[str, Decimal]] = {}
    by_status: dict[str, int] = {}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
        if item["status"] not in (Status.EXTRACTED.value, Status.REVIEWED.value) or item.get("total") is None:
            continue
        cur = totals.setdefault(item["currency"], {})
        cat = item.get("category") or "other"
        cur[cat] = cur.get(cat, Decimal(0)) + Decimal(item["total"])
    return {
        "totals": {c: {k: str(v) for k, v in sorted(cats.items())} for c, cats in sorted(totals.items())},
        "grand_totals": {c: str(sum(cats.values(), Decimal(0))) for c, cats in sorted(totals.items())},
        "receipts_by_status": dict(sorted(by_status.items())),
    }


def release_claim(store: ReceiptStore, user: str, receipt_id: str) -> None:
    """Undo claim_for_extraction after a failure, so the retried event is processed."""
    store.table.update_item(Key=store.key(user, receipt_id), UpdateExpression="REMOVE processing_etag")


def mark_review(store: ReceiptStore, user: str, receipt_id: str, reasons: list[str]) -> None:
    store.table.update_item(
        Key=store.key(user, receipt_id),
        UpdateExpression=STATUS_UPDATE,
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": Status.NEEDS_REVIEW.value, ":r": reasons, ":now": _now(), ":one": 1},
    )


def create_import(store: ReceiptStore, user: str, import_id: str, s3_key: str) -> dict[str, Any]:
    item = {
        "PK": f"USER#{user}",
        "SK": f"IMPORT#{import_id}",
        "import_id": import_id,
        "user": user,
        "s3_key": s3_key,
        "status": "WAITING",
        "created_at": _now(),
        "added": 0,
        "skipped": 0,
        "expires_at": int(time.time()) + UPLOAD_TTL_SECONDS,
    }
    store.table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
    return item


def finish_import(store: ReceiptStore, user: str, import_id: str, added: int, skipped: list[str], status: str) -> None:
    store.table.update_item(
        Key={"PK": f"USER#{user}", "SK": f"IMPORT#{import_id}"},
        UpdateExpression=(
            "SET #s = :s, added = :a, skipped = :k, skipped_files = :f, finished_at = :now REMOVE expires_at"
        ),
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": status, ":a": added, ":k": len(skipped), ":f": skipped[:50], ":now": _now()},
    )
