"""What a receipt becomes, and the checks it has to pass before it counts as an expense."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

CATEGORIES = ("meals", "travel", "lodging", "office", "software", "transport", "other")


class Status(StrEnum):
    UPLOADED = "UPLOADED"  # waiting for extraction
    EXTRACTED = "EXTRACTED"  # read automatically, checks passed
    NEEDS_REVIEW = "NEEDS_REVIEW"  # read, but a person should look
    REVIEWED = "REVIEWED"  # a person confirmed or corrected it
    FAILED = "FAILED"  # not a receipt, unreadable, or the model declined


def normalize_currency(v: str | None) -> str | None:
    if v is None:
        return v
    v = v.strip().upper()
    if len(v) != 3 or not (v.isascii() and v.isalpha()):
        raise ValueError("currency must be a 3-letter ISO code")
    return v


class LineItem(BaseModel):
    description: str = Field(max_length=200)
    amount: Decimal


class Extraction(BaseModel):
    """Exactly what the model is asked to return (also used as the JSON schema)."""

    is_receipt: bool
    merchant: str | None = Field(default=None, max_length=120)
    purchase_date: date | None = None
    currency: str | None = Field(default=None, description="ISO 4217 code, e.g. EUR")
    total: Decimal | None = None
    tax: Decimal | None = None
    category: str | None = Field(default=None, description="one of: " + ", ".join(CATEGORIES))
    line_items: list[LineItem] = Field(default_factory=list, max_length=100)
    confidence: float = Field(ge=0, le=1, description="how sure the reading is, 0 to 1")

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str | None) -> str | None:
        return normalize_currency(v)

    @field_validator("category")
    @classmethod
    def _category(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip().lower()
        return v if v in CATEGORIES else "other"


class Correction(BaseModel):
    """What a person may change when reviewing a receipt."""

    merchant: str | None = Field(default=None, min_length=1, max_length=120)
    purchase_date: date | None = None
    currency: str | None = None
    total: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=3)
    tax: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=3)
    category: str | None = None

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str | None) -> str | None:
        return normalize_currency(v)

    @field_validator("category")
    @classmethod
    def _category(cls, v: str | None) -> str | None:
        if v is not None and v not in CATEGORIES:
            raise ValueError("category must be one of: " + ", ".join(CATEGORIES))
        return v

    @model_validator(mode="after")
    def _something(self) -> Correction:
        if not self.model_fields_set:
            raise ValueError("send at least one field to change")
        return self


def still_missing(receipt: Mapping[str, Any]) -> list[str]:
    """What an expense can't do without. A person can override a doubt, but not leave these out."""
    names = {"merchant": "merchant", "purchase_date": "date", "total": "total", "currency": "currency"}
    return [label for field, label in names.items() if receipt.get(field) in (None, "")]


def review_reasons(x: Extraction, today: date, review_below: float) -> list[str]:
    """Plain checks on what the model read. Any reason sends the receipt to a person."""
    reasons: list[str] = []
    if x.confidence < review_below:
        reasons.append(f"low confidence ({x.confidence:.2f})")
    if x.total is None or x.currency is None or x.purchase_date is None or not x.merchant:
        reasons.append("missing merchant, date, total or currency")
    if x.total is not None and x.total <= 0:
        reasons.append("total is not positive")
    if x.tax is not None and x.total is not None and x.tax > x.total:
        reasons.append("tax is larger than the total")
    if x.purchase_date is not None and x.purchase_date > today:
        reasons.append("date is in the future")
    if x.line_items and x.total is not None:
        items = sum((i.amount for i in x.line_items), Decimal(0))
        # Line items may or may not include tax; accept either, within a cent per item.
        slack = Decimal("0.01") * len(x.line_items)
        candidates = [items, items + (x.tax or 0)]
        if all(abs(c - x.total) > slack for c in candidates):
            reasons.append(f"line items add up to {items}, not {x.total}")
    return reasons
