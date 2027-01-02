from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from tallybox.handlers import api
from tallybox.models import Extraction, Status
from tallybox.store import finish_import

from .conftest import GOOD

USER = "user-1"


@pytest.fixture
def env(aws: SimpleNamespace) -> Iterator[SimpleNamespace]:
    api._deps.cache_clear()
    yield aws
    api._deps.cache_clear()


def call(
    route: str,
    user: str | None = USER,
    body: Any = None,
    path: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    event: dict[str, Any] = {
        "routeKey": route,
        "pathParameters": path,
        "queryStringParameters": query,
        "headers": headers or {},
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": user}}}} if user else {},
    }
    res = api.handler(event, None)
    return res["statusCode"], json.loads(res["body"]), res["headers"]


def _seed(env: SimpleNamespace, rid: str, **change: Any) -> None:
    env.store.create_pending(USER, rid, f"receipts/{USER}/{rid}.jpg")
    x = Extraction.model_validate({**GOOD, **change})
    env.store.save_extraction(USER, rid, x, Status.EXTRACTED, [])


def test_upload_is_a_presigned_post_with_limits(env: SimpleNamespace) -> None:
    status, body, _ = call("POST /receipts", body={"content_type": "image/png"})
    assert status == 201
    upload = body["upload"]
    assert upload["fields"]["key"] == f"receipts/{USER}/{body['receipt_id']}.png"
    assert upload["fields"]["Content-Type"] == "image/png"
    policy = json.loads(base64.b64decode(upload["fields"]["policy"]))
    assert ["content-length-range", 1, 10 * 1024 * 1024] in policy["conditions"]
    assert env.store.get(USER, body["receipt_id"])["status"] == "UPLOADED"

    assert call("POST /receipts", body={"content_type": "application/pdf"})[0] == 400
    assert call("POST /receipts", user=None, body={"content_type": "image/png"})[0] == 401


def test_list_get_and_report(env: SimpleNamespace) -> None:
    _seed(env, "20270104T100000-00000001")
    _seed(env, "20270105T100000-00000002", total="100.00", line_items=[], category="travel", currency="GBP", tax=None)
    _seed(env, "20270106T100000-00000003", purchase_date="2026-10-30")

    status, body, _ = call("GET /receipts", query={"month": "2026-11"})
    assert status == 200
    assert [r["receipt_id"] for r in body["receipts"]] == ["20270105T100000-00000002", "20270104T100000-00000001"]
    assert "PK" not in body["receipts"][0]

    status, body, headers = call("GET /receipts/{id}", path={"id": "20270104T100000-00000001"})
    assert status == 200
    assert headers["etag"] == '"1"'
    assert body["image_url"].startswith("https://")
    assert call("GET /receipts/{id}", path={"id": "nope"})[0] == 404
    assert call("GET /receipts/{id}", user="someone-else", path={"id": "20270104T100000-00000001"})[0] == 404

    status, body, _ = call("GET /reports/{month}", path={"month": "2026-11"})
    assert body["grand_totals"] == {"EUR": "23.40", "GBP": "100.00"}
    assert body["totals"]["GBP"] == {"travel": "100.00"}
    assert call("GET /receipts", query={"month": "2026-13"})[0] == 400


def test_corrections_need_the_current_version(env: SimpleNamespace) -> None:
    rid = "20270104T100000-00000001"
    _seed(env, rid)
    path = {"id": rid}
    assert call("PATCH /receipts/{id}", body={"total": "25.00"}, path=path)[0] == 428
    status, body, headers = call(
        "PATCH /receipts/{id}",
        body={"total": "25.00", "purchase_date": "2026-12-01"},
        path=path,
        headers={"If-Match": '"1"'},
    )
    assert status == 200
    assert body["status"] == "REVIEWED"
    assert body["total"] == "25.00"
    assert headers["etag"] == '"2"'
    assert env.store.get(USER, rid)["GSI1PK"] == f"USER#{USER}#MONTH#2026-12"
    # Someone else still holding version 1 can't overwrite it.
    assert call("PATCH /receipts/{id}", body={"total": "1"}, path=path, headers={"If-Match": "1"})[0] == 409
    assert call("PATCH /receipts/{id}", body={"category": "gadgets"}, path=path, headers={"If-Match": "2"})[0] == 400


def test_receipt_still_being_read_cannot_be_corrected(env: SimpleNamespace) -> None:
    rid = "20270104T100000-00000009"
    env.store.create_pending(USER, rid, f"receipts/{USER}/{rid}.jpg")
    status, _body, _ = call("PATCH /receipts/{id}", body={"total": "5"}, path={"id": rid}, headers={"If-Match": "0"})
    assert status == 409


def test_a_reviewed_receipt_is_a_whole_expense(env: SimpleNamespace) -> None:
    """One without a currency used to break the whole month's report."""
    rid = "20270104T100000-00000001"
    env.store.create_pending(USER, rid, f"receipts/{USER}/{rid}.jpg")
    env.store.mark(USER, rid, Status.NEEDS_REVIEW, ["the model declined to read this image"])

    def fix(body: dict[str, Any]) -> tuple[int, Any]:
        return call("PATCH /receipts/{id}", body=body, path={"id": rid}, headers={"If-Match": '"1"'})[:2]

    assert fix({"total": "12.00", "merchant": "Kiosk"}) == (400, {"error": "add the date, currency first"})
    assert fix({"total": None, "merchant": "Kiosk", "purchase_date": "2026-11-03", "currency": "EUR"})[0] == 400
    assert fix({"total": "1e40", "merchant": "Kiosk", "purchase_date": "2026-11-03", "currency": "EUR"})[0] == 400
    whole = {"total": "12.00", "merchant": "Kiosk", "purchase_date": "2026-11-03", "currency": "EUR"}
    assert fix(whole)[1]["status"] == "REVIEWED"
    status, body, _ = call("GET /reports/{month}", path={"month": "2026-11"})
    assert (status, body["totals"]) == (200, {"EUR": {"other": "12.00"}})


def test_an_import_can_be_followed(env: SimpleNamespace) -> None:
    import_id = call("POST /imports")[1]["import_id"]
    path = {"id": import_id}
    assert call("GET /imports/{id}", path=path)[1]["status"] == "WAITING"
    finish_import(env.store, USER, import_id, 3, ["notes.txt: not an image"], "DONE")
    status, body, _ = call("GET /imports/{id}", path=path)
    assert status == 200
    assert (body["added"], body["skipped_files"]) == ("3", ["notes.txt: not an image"])
    assert not {"PK", "user", "s3_key"} & body.keys()
    assert call("GET /imports/{id}", path=path, user="someone-else")[0] == 404


def test_a_body_in_base64_is_read(env: SimpleNamespace) -> None:
    event = {
        "routeKey": "POST /receipts",
        "body": base64.b64encode(b'{"content_type": "image/png"}').decode(),
        "isBase64Encoded": True,
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": USER}}}},
    }
    assert api.handler(event, None)["statusCode"] == 201
    assert api.handler({**event, "body": "%%"}, None)["statusCode"] == 400


def test_import_upload_and_unknown_route(env: SimpleNamespace) -> None:
    status, body, _ = call("POST /imports")
    assert status == 201
    assert body["upload"]["fields"]["key"] == f"imports/{USER}/{body['import_id']}.zip"
    assert call("DELETE /receipts")[0] == 404
