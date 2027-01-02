"""Lambda behind an API Gateway HTTP API with a Cognito JWT authorizer.

POST  /receipts              start an upload: returns a presigned POST for one image
GET   /receipts?month=       receipts for a month (by purchase date)
GET   /receipts/{id}         one receipt, with a short-lived link to the image
PATCH /receipts/{id}         a person's corrections (needs If-Match: <version>)
GET   /reports/{month}       totals per currency and category
POST  /imports               start a bulk import: returns a presigned POST for a zip of images
GET   /imports/{id}          how the import went, and which files were left out and why
"""

from __future__ import annotations

import base64
import json
import logging
import re
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
from pydantic import ValidationError

from tallybox.config import Settings
from tallybox.models import Correction
from tallybox.store import (
    Incomplete,
    ReceiptStore,
    StaleUpdate,
    create_import,
    get_import,
    month_report,
    new_receipt_id,
)

log = logging.getLogger()
log.setLevel(logging.INFO)

IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
RID = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{8}$")
MAX_IMPORT_BYTES = 2 * 1024**3
PUBLIC_FIELDS = (
    "receipt_id",
    "status",
    "merchant",
    "purchase_date",
    "currency",
    "total",
    "tax",
    "category",
    "line_items",
    "confidence",
    "review_reasons",
    "created_at",
    "updated_at",
    "version",
    "source",
)
IMPORT_FIELDS = ("import_id", "status", "added", "skipped", "skipped_files", "created_at", "finished_at")


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@cache
def _deps() -> tuple[Settings, ReceiptStore, Any]:
    settings = Settings.from_env()
    return settings, ReceiptStore(boto3.resource("dynamodb").Table(settings.table)), boto3.client("s3")


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def respond(status: int, body: Any, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", **(headers or {})},
        "body": json.dumps(body, default=_json),
    }


def public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in PUBLIC_FIELDS if k in item}


def _user(event: dict[str, Any]) -> str:
    try:
        sub: str = event["requestContext"]["authorizer"]["jwt"]["claims"]["sub"]
    except KeyError as e:
        raise HttpError(401, "not signed in") from e
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", sub):
        raise HttpError(401, "unexpected user id")
    return sub


def _body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or "{}"
    try:
        if event.get("isBase64Encoded"):  # API Gateway does this to content types it doesn't take for text
            raw = base64.b64decode(raw)
        body = json.loads(raw)
    except ValueError as e:
        raise HttpError(400, "body must be JSON") from e
    if not isinstance(body, dict):
        raise HttpError(400, "body must be a JSON object")
    return body


def start_upload(event: dict[str, Any]) -> dict[str, Any]:
    settings, store, s3 = _deps()
    user = _user(event)
    content_type = _body(event).get("content_type")
    if content_type not in IMAGE_TYPES:
        raise HttpError(400, "content_type must be one of " + ", ".join(IMAGE_TYPES))
    rid = new_receipt_id()
    key = f"receipts/{user}/{rid}.{IMAGE_TYPES[content_type]}"
    store.create_pending(user, rid, key)
    # A presigned POST (not PUT) so S3 itself enforces the size limit and content type.
    upload = s3.generate_presigned_post(
        Bucket=settings.bucket,
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[["content-length-range", 1, settings.max_upload_bytes], {"Content-Type": content_type}],
        ExpiresIn=settings.upload_url_seconds,
    )
    return respond(201, {"receipt_id": rid, "upload": upload})


def list_receipts(event: dict[str, Any]) -> dict[str, Any]:
    _, store, _ = _deps()
    month = (event.get("queryStringParameters") or {}).get("month", "")
    if not MONTH.match(month):
        raise HttpError(400, "month must look like 2027-01")
    return respond(200, {"month": month, "receipts": [public(i) for i in store.list_month(_user(event), month)]})


def _path_id(event: dict[str, Any], what: str) -> str:
    rid: str = (event.get("pathParameters") or {}).get("id", "")
    if not RID.match(rid):
        raise HttpError(404, f"{what} not found")
    return rid


def get_receipt(event: dict[str, Any]) -> dict[str, Any]:
    settings, store, s3 = _deps()
    item = store.get(_user(event), _path_id(event, "receipt"))
    if item is None:
        raise HttpError(404, "receipt not found")
    body = public(item)
    body["image_url"] = s3.generate_presigned_url(
        "get_object", Params={"Bucket": settings.bucket, "Key": item["s3_key"]}, ExpiresIn=60
    )
    return respond(200, body, {"etag": f'"{item["version"]}"'})


def correct_receipt(event: dict[str, Any]) -> dict[str, Any]:
    _, store, _ = _deps()
    user, rid = _user(event), _path_id(event, "receipt")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if "if-match" not in headers:
        raise HttpError(428, "send If-Match with the receipt's version")
    try:
        version = int(headers["if-match"].strip('" W/'))
        fix = Correction.model_validate(_body(event))
    except ValueError as e:
        msg = e.errors()[0]["msg"] if isinstance(e, ValidationError) else "If-Match must be a version number"
        raise HttpError(400, msg) from e
    if store.get(user, rid) is None:
        raise HttpError(404, "receipt not found")
    try:
        item = store.apply_correction(user, rid, fix, version)
    except Incomplete as e:
        raise HttpError(400, "add the " + ", ".join(e.missing) + " first") from e
    except StaleUpdate as e:
        raise HttpError(409, "the receipt changed since you loaded it, or it is still being read") from e
    return respond(200, public(item), {"etag": f'"{item["version"]}"'})


def report(event: dict[str, Any]) -> dict[str, Any]:
    _, store, _ = _deps()
    month = (event.get("pathParameters") or {}).get("month", "")
    if not MONTH.match(month):
        raise HttpError(400, "month must look like 2027-01")
    return respond(200, {"month": month, **month_report(store.list_month(_user(event), month))})


def start_import(event: dict[str, Any]) -> dict[str, Any]:
    settings, store, s3 = _deps()
    user = _user(event)
    import_id = new_receipt_id()
    key = f"imports/{user}/{import_id}.zip"
    create_import(store, user, import_id, key)
    upload = s3.generate_presigned_post(
        Bucket=settings.bucket,
        Key=key,
        Fields={"Content-Type": "application/zip"},
        Conditions=[["content-length-range", 1, MAX_IMPORT_BYTES], {"Content-Type": "application/zip"}],
        ExpiresIn=settings.upload_url_seconds,
    )
    return respond(201, {"import_id": import_id, "upload": upload})


def import_status(event: dict[str, Any]) -> dict[str, Any]:
    _, store, _ = _deps()
    item = get_import(store, _user(event), _path_id(event, "import"))
    if item is None:
        raise HttpError(404, "import not found")
    return respond(200, {k: item[k] for k in IMPORT_FIELDS if k in item})


ROUTES = {
    "POST /receipts": start_upload,
    "GET /receipts": list_receipts,
    "GET /receipts/{id}": get_receipt,
    "PATCH /receipts/{id}": correct_receipt,
    "GET /reports/{month}": report,
    "POST /imports": start_import,
    "GET /imports/{id}": import_status,
}


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    route = ROUTES.get(event.get("routeKey", ""))
    if route is None:
        return respond(404, {"error": "no such route"})
    try:
        return route(event)
    except HttpError as e:
        return respond(e.status, {"error": str(e)})
    except Exception:
        log.exception("unhandled error on %s", event.get("routeKey"))
        return respond(500, {"error": "something went wrong"})
