"""Reads a receipt image with Claude on Amazon Bedrock and checks the result.

The model answers in a JSON schema (structured outputs), so the reply always parses;
the checks in models.review_reasons then decide whether a person should look at it.
A refusal falls back to an earlier model on the client, and if that also declines the
receipt is marked for review instead of being guessed.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from anthropic import transform_schema
from pydantic import ValidationError

from tallybox.images import BadImage, prepare
from tallybox.models import CATEGORIES, Extraction, Status, review_reasons

log = logging.getLogger(__name__)

SYSTEM = f"""You read photos of receipts for an expense app.
Return what the receipt says, not what you expect it to say. If a field is not printed or you
cannot read it, leave it null. Amounts are numbers with a dot as the decimal separator.
Use the currency printed on the receipt; if only a symbol is shown, pick the currency the
merchant's country uses. purchase_date is the date of the purchase, not of printing.
category is one of: {", ".join(CATEGORIES)}.
confidence is how sure you are that merchant, date, total and currency are right (0 to 1).
If the image is not a receipt or invoice, set is_receipt to false and leave the rest empty."""


class MessagesClient(Protocol):
    """The part of the Anthropic client this module uses; tests pass a fake."""

    @property
    def beta(self) -> Any: ...


@dataclass
class Outcome:
    status: Status
    extraction: Extraction | None
    reasons: list[str] = field(default_factory=list)
    model: str | None = None


def make_client(region: str, fallback_model: str) -> MessagesClient:
    """Claude in Amazon Bedrock (bedrock-mantle), signed with the Lambda's or instance's IAM role."""
    from anthropic import AnthropicBedrockMantle, BetaRefusalFallbackMiddleware

    client: MessagesClient = AnthropicBedrockMantle(
        aws_region=region,
        max_retries=3,
        middleware=[BetaRefusalFallbackMiddleware([{"model": fallback_model}])],
    )
    return client


class Extractor:
    def __init__(self, client: MessagesClient, model: str, review_below: float) -> None:
        self.client = client
        self.model = model
        self.review_below = review_below
        # Structured outputs take a subset of JSON Schema and refuse the request otherwise: every object
        # closed, no limits on lengths or numbers. The SDK turns the model into that subset, and
        # Pydantic still holds the reply to the full rules below.
        self.schema = transform_schema(Extraction)

    def read(self, image: bytes, today: date) -> Outcome:
        try:
            image, media = prepare(image)
        except BadImage as e:
            return Outcome(Status.FAILED, None, [str(e)])

        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=4096,
            system=SYSTEM,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": self.schema}},
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": media, "data": base64.b64encode(image).decode()},
                        },
                        {"type": "text", "text": f"Read this receipt. Today is {today.isoformat()}."},
                    ],
                }
            ],
        )
        if response.stop_reason == "refusal":
            return Outcome(Status.NEEDS_REVIEW, None, ["the model declined to read this image"], response.model)
        if response.stop_reason == "max_tokens":
            return Outcome(Status.NEEDS_REVIEW, None, ["the reply was cut off"], response.model)

        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        try:
            extraction = Extraction.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError) as e:
            log.warning("unparseable extraction: %s", e)
            return Outcome(Status.NEEDS_REVIEW, None, ["the reply did not match the expected fields"], response.model)

        if not extraction.is_receipt:
            return Outcome(Status.FAILED, extraction, ["the image is not a receipt"], response.model)
        reasons = review_reasons(extraction, today, self.review_below)
        status = Status.NEEDS_REVIEW if reasons else Status.EXTRACTED
        return Outcome(status, extraction, reasons, response.model)
