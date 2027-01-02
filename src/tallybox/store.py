"""DynamoDB single-table storage.

Keys:
  PK  USER#<user>                    SK  RECEIPT#<receipt id>       one item per receipt
  GSI1PK USER#<user>#MONTH#<yyyy-mm> GSI1SK <purchase date>#<id>   receipts by month, for lists and reports

Receipt ids start with a UTC timestamp, so a user's receipts sort by time on the key alone.
"""

from __future__ import annotations

import secrets
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr, Key

from tallybox.models import Correction, Extraction, Status, still_missing

UPLOAD_TTL_SECONDS = 24 * 3600
IMPORT_KEPT_SECONDS = 90 * 24 * 3600
# Longer than the extract Lambda may run, shorter than that plus the minute before its first retry.
LEASE_SECONDS = 150
STATUS_UPDATE = "SET #s = :s, review_reasons = :r, updated_at = :now, version = version + :one REMOVE lease_until"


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


# A person can work on these; the others are waiting for a reading or have none.
CORRECTABLE = (Status.EXTRACTED.value, Status.NEEDS_REVIEW.value, Status.REVIEWED.value)


@dataclass(frozen=True)
class StaleUpdate(Exception):
    receipt_id: str


class Superseded(Exception):
    """Another reading of this receipt took over, for a newer upload, so this one is dropped."""


@dataclass(frozen=True)
class Incomplete(Exception):
    missing: list[str]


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
        while a new upload under the same key (a different ETag) is processed again. The claim is a
        lease: if the Lambda dies or times out while it reads, nobody is left to give the claim
        back, and the retry may take over once the lease has run out. What a person has reviewed
        is never read over.
        """
        now = int(time.time())
        try:
            self.table.update_item(
                Key=self.key(user, receipt_id),
                UpdateExpression="SET processing_etag = :e, lease_until = :until, updated_at = :now REMOVE expires_at",
                ConditionExpression=(
                    "attribute_exists(PK) AND #s <> :reviewed AND "
                    "(attribute_not_exists(processing_etag) OR processing_etag <> :e OR lease_until < :seconds)"
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":e": etag,
                    ":now": _now(),
                    ":until": now + LEASE_SECONDS,
                    ":seconds": now,
                    ":reviewed": Status.REVIEWED.value,
                },
            )
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def _finish(self, user: str, receipt_id: str, etag: str | None, **update: Any) -> None:
        """Writes the result of a reading, if that reading still holds the claim."""
        if etag is not None:
            update["ConditionExpression"] = Attr("processing_etag").eq(etag) & Attr("lease_until").exists()
        try:
            self.table.update_item(Key=self.key(user, receipt_id), **update)
        except self.table.meta.client.exceptions.ConditionalCheckFailedException as e:
            raise Superseded(receipt_id) from e

    def save_extraction(
        self,
        user: str,
        receipt_id: str,
        x: Extraction,
        status: Status,
        reasons: list[str],
        etag: str | None = None,
    ) -> None:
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
        self._finish(
            user,
            receipt_id,
            etag,
            UpdateExpression=expr + ", #version = #version + :one REMOVE lease_until",
            ExpressionAttributeNames={**names, "#version": "version"},
            ExpressionAttributeValues={**values, ":one": 1},
        )

    def mark(self, user: str, receipt_id: str, status: Status, reasons: list[str], etag: str | None = None) -> None:
        """The outcome when there is no reading to keep: failed, or for a person to fill in."""
        self._finish(
            user,
            receipt_id,
            etag,
            UpdateExpression=STATUS_UPDATE,
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": status.value, ":r": reasons, ":now": _now(), ":one": 1},
        )

    def release_claim(self, user: str, receipt_id: str, etag: str) -> None:
        """Undo claim_for_extraction after a failure, so the retried event is processed."""
        with suppress(Superseded):
            self._finish(user, receipt_id, etag, UpdateExpression="REMOVE processing_etag, lease_until")

    def same_purchase(self, user: str, receipt_id: str, x: Extraction) -> str | None:
        """Another receipt for the same shop, day and amount: the same paper photographed twice, more
        often than not. Two read at the same moment can miss each other, as the index trails a little."""
        if x.purchase_date is None or x.total is None or not x.merchant:
            return None
        day = x.purchase_date.isoformat()
        found = self.table.query(
            IndexName="GSI1",
            KeyConditionExpression=Key("GSI1PK").eq(f"USER#{user}#MONTH#{day[:7]}")
            & Key("GSI1SK").begins_with(f"{day}#"),
            FilterExpression=Attr("total").eq(x.total) & Attr("currency").eq(x.currency),
        )["Items"]
        for item in found:
            if item["receipt_id"] != receipt_id and str(item.get("merchant")).casefold() == x.merchant.casefold():
                return str(item["receipt_id"])
        return None

    def apply_correction(self, user: str, receipt_id: str, fix: Correction, expected_version: int) -> dict[str, Any]:
        """A person's review. Optimistic locking on version, so two tabs can't overwrite each other.

        The result has to be a whole expense: one without a currency or a date can't be added up.
        """
        fields: dict[str, Any] = {"status": Status.REVIEWED.value, "updated_at": _now(), "review_reasons": []}
        for name in sorted(fix.model_fields_set):
            value = getattr(fix, name)
            fields[name] = value.isoformat() if hasattr(value, "isoformat") else value
        current = self.get(user, receipt_id) or {}
        # Checked again by the condition below; here so a stale or unread one isn't called incomplete.
        if current.get("version") != expected_version or current.get("status") not in CORRECTABLE:
            raise StaleUpdate(receipt_id)
        missing = still_missing({**current, **fields})
        if missing:
            raise Incomplete(missing)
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
                    **{f":ok{i}": status for i, status in enumerate(CORRECTABLE)},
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
        if item["status"] not in (Status.EXTRACTED.value, Status.REVIEWED.value) or still_missing(item):
            continue
        cur = totals.setdefault(item["currency"], {})
        cat = item.get("category") or "other"
        cur[cat] = cur.get(cat, Decimal(0)) + Decimal(item["total"])
    return {
        "totals": {c: {k: str(v) for k, v in sorted(cats.items())} for c, cats in sorted(totals.items())},
        "grand_totals": {c: str(sum(cats.values(), Decimal(0))) for c, cats in sorted(totals.items())},
        "receipts_by_status": dict(sorted(by_status.items())),
    }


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
            "SET #s = :s, added = :a, skipped = :k, skipped_files = :f, finished_at = :now, expires_at = :until"
        ),
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":s": status,
            ":a": added,
            ":k": len(skipped),
            ":f": skipped[:50],
            ":now": _now(),
            ":until": int(time.time()) + IMPORT_KEPT_SECONDS,
        },
    )


def get_import(store: ReceiptStore, user: str, import_id: str) -> dict[str, Any] | None:
    item: dict[str, Any] | None = store.table.get_item(Key={"PK": f"USER#{user}", "SK": f"IMPORT#{import_id}"}).get(
        "Item"
    )
    return item
