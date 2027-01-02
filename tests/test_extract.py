import base64
from datetime import date
from io import BytesIO

from PIL import Image

from tallybox.extract import Extractor
from tallybox.images import LONGEST_SIDE, MAX_BYTES, prepare, sniff_media_type
from tallybox.models import Status

from .conftest import GOOD, JPEG, PNG, FakeClient, photo, reply

TODAY = date(2027, 1, 10)


def test_sniffs_image_types() -> None:
    assert sniff_media_type(JPEG) == "image/jpeg"
    assert sniff_media_type(PNG) == "image/png"
    assert sniff_media_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_media_type(b"RIFF\x00\x00\x00\x00WAVE") is None
    assert sniff_media_type(b"%PDF-1.7") is None


def test_reads_a_receipt_with_structured_output() -> None:
    client = FakeClient(reply(GOOD))
    outcome = Extractor(client, "anthropic.claude-opus-5-5", 0.8).read(JPEG, TODAY)
    assert outcome.status == Status.EXTRACTED
    assert outcome.extraction is not None
    assert outcome.extraction.merchant == "Café Lumen"

    [req] = client.requests
    assert req["model"] == "anthropic.claude-opus-5-5"
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert "is_receipt" in req["output_config"]["format"]["schema"]["properties"]
    assert "temperature" not in req
    assert "thinking" not in req
    image = req["messages"][0]["content"][0]
    assert image["source"]["media_type"] == "image/jpeg"
    assert base64.b64decode(image["source"]["data"]) == JPEG
    assert "Today is 2027-01-10" in req["messages"][0]["content"][1]["text"]


def test_doubtful_reading_goes_to_review() -> None:
    outcome = Extractor(FakeClient(reply({**GOOD, "confidence": 0.4})), "m", 0.8).read(JPEG, TODAY)
    assert outcome.status == Status.NEEDS_REVIEW
    assert outcome.reasons == ["low confidence (0.40)"]


def test_refusal_and_bad_replies_go_to_review_not_guesses() -> None:
    ex = Extractor(FakeClient(reply("", "refusal"), reply("not json"), reply(GOOD, "max_tokens")), "m", 0.8)
    assert ex.read(JPEG, TODAY).reasons == ["the model declined to read this image"]
    assert ex.read(JPEG, TODAY).reasons == ["the reply did not match the expected fields"]
    assert ex.read(JPEG, TODAY).reasons == ["the reply was cut off"]


def test_not_a_receipt_and_not_an_image_fail() -> None:
    ex = Extractor(FakeClient(reply({"is_receipt": False, "confidence": 0.9})), "m", 0.8)
    assert ex.read(PNG, TODAY).status == Status.FAILED
    client = FakeClient()
    assert Extractor(client, "m", 0.8).read(b"%PDF-1.7", TODAY).status == Status.FAILED
    assert client.requests == []  # never sent to the model


def test_a_large_sideways_phone_photo_is_turned_and_scaled_down() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # stored sideways
    big = photo(size=(4000, 3000), quality=95, exif=exif)
    assert len(big) > MAX_BYTES
    data, media = prepare(big)
    assert media == "image/jpeg"
    assert len(data) <= MAX_BYTES
    with Image.open(BytesIO(data)) as im:
        assert im.height == LONGEST_SIDE
        assert im.width < im.height
    # A small one that is upright goes as it came.
    assert prepare(JPEG) == (JPEG, "image/jpeg")


def test_a_damaged_photo_says_so_and_costs_no_model_call() -> None:
    client = FakeClient()
    outcome = Extractor(client, "m", 0.8).read(JPEG[: len(JPEG) // 3], TODAY)
    assert (outcome.status, outcome.reasons) == (Status.FAILED, ["the image is damaged"])
    assert client.requests == []
