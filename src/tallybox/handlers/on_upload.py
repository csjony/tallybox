"""Lambda: S3 ObjectCreated on receipts/ -> extract with Bedrock -> DynamoDB."""

from __future__ import annotations

import logging
import urllib.parse
from functools import cache
from typing import Any

import boto3

from tallybox.config import Settings
from tallybox.extract import Extractor, make_client
from tallybox.process import process_object
from tallybox.store import ReceiptStore

logging.getLogger().setLevel(logging.INFO)


@cache
def _deps() -> tuple[Settings, ReceiptStore, Any, Extractor]:
    # Built once per Lambda container and reused across invocations.
    settings = Settings.from_env()
    store = ReceiptStore(boto3.resource("dynamodb").Table(settings.table))
    s3 = boto3.client("s3")
    extractor = Extractor(make_client(settings.region, settings.fallback_model), settings.model, settings.review_below)
    return settings, store, s3, extractor


def handler(event: dict[str, Any], context: object) -> dict[str, list[str]]:
    settings, store, s3, extractor = _deps()
    results: list[str] = []
    for record in event.get("Records", []):
        obj = record["s3"]["object"]
        key = urllib.parse.unquote_plus(obj["key"])
        results.append(
            process_object(
                store,
                s3,
                extractor,
                record["s3"]["bucket"]["name"],
                key,
                obj.get("eTag", ""),
                settings.max_upload_bytes,
            )
        )
    return {"results": results}
