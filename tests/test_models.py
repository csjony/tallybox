from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from tallybox.models import Correction, Extraction, review_reasons

from .conftest import GOOD

TODAY = date(2027, 1, 10)


def test_clean_receipt_needs_no_review() -> None:
    x = Extraction.model_validate(GOOD)
    assert x.currency == "EUR"
    assert review_reasons(x, TODAY, 0.8) == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"confidence": 0.5}, "low confidence"),
        ({"total": None}, "missing merchant"),
        ({"total": "-1", "line_items": []}, "not positive"),
        ({"tax": "99"}, "tax is larger"),
        ({"purchase_date": "2027-02-01"}, "future"),
        ({"total": "30.00"}, "line items add up to 23.40"),
    ],
)
def test_review_reasons(change: dict[str, object], reason: str) -> None:
    x = Extraction.model_validate({**GOOD, **change})
    assert any(reason in r for r in review_reasons(x, TODAY, 0.8))


def test_line_items_may_exclude_tax() -> None:
    x = Extraction.model_validate({**GOOD, "line_items": [{"description": "Lunch", "amount": "19.50"}]})
    assert review_reasons(x, TODAY, 0.8) == []
    assert x.total == Decimal("23.40")


def test_unknown_category_becomes_other_and_bad_currency_fails() -> None:
    assert Extraction.model_validate({**GOOD, "category": "Gadgets"}).category == "other"
    with pytest.raises(ValidationError):
        Extraction.model_validate({**GOOD, "currency": "euro"})


def test_correction_needs_a_field_and_known_category() -> None:
    with pytest.raises(ValidationError, match="at least one field"):
        Correction.model_validate({})
    with pytest.raises(ValidationError, match="category"):
        Correction.model_validate({"category": "gadgets"})
    assert Correction.model_validate({"currency": "gbp"}).currency == "GBP"
