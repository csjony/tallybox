"""Turns one uploaded object into a receipt record. Used by the S3-triggered Lambda."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tallybox.extract import Extractor
from tallybox.models import Status
from tallybox.store import ReceiptStore, Superseded

log = logging.getLogger(__name__)

# receipts/<user>/<receipt id>.<ext>
RECEIPT_KEY = re.compile(
    r"^receipts/(?P<user>[A-Za-z0-9-]{1,64})/(?P<rid>\d{8}T\d{6}-[0-9a-f]{8})\.(jpg|jpeg|png|webp|gif)$"
)


@dataclass(frozen=True)
class ParsedKey:
    user: str
    receipt_id: str


def parse_key(key: str) -> ParsedKey | None:
    m = RECEIPT_KEY.match(key)
    return ParsedKey(m["user"], m["rid"]) if m else None


def process_object(
    store: ReceiptStore, s3: Any, extractor: Extractor, bucket: str, key: str, etag: str, max_bytes: int
) -> str:
    """Returns what happened, for logs and tests: skipped, duplicate, superseded, or the new status."""
    parsed = parse_key(key)
    if parsed is None:
        log.warning("ignoring object with unexpected key %s", key)
        return "skipped"
    if not store.claim_for_extraction(parsed.user, parsed.receipt_id, etag):
        log.info("already processed %s (etag %s)", key, etag)
        return "duplicate"
    user, rid = parsed.user, parsed.receipt_id
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        if head["ContentLength"] > max_bytes:
            store.mark(user, rid, Status.FAILED, ["file is too large"], etag)
            return Status.FAILED.value
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        outcome = extractor.read(body, today=datetime.now(UTC).date())
        if outcome.extraction is not None and outcome.status != Status.FAILED:
            twin = store.same_purchase(user, rid, outcome.extraction)
            if twin:
                outcome.status = Status.NEEDS_REVIEW
                outcome.reasons.append(f"same shop, day and total as receipt {twin}")
            store.save_extraction(user, rid, outcome.extraction, outcome.status, outcome.reasons, etag)
        else:
            store.mark(user, rid, outcome.status, outcome.reasons, etag)
        log.info("receipt %s: %s %s (model %s)", rid, outcome.status, outcome.reasons, outcome.model)
        return outcome.status.value
    except Superseded:
        log.info("receipt %s: a newer upload took over", rid)
        return "superseded"
    except Exception:
        # Let the event be retried (Lambda retries async events, then sends them to the DLQ).
        store.release_claim(user, rid, etag)
        raise
