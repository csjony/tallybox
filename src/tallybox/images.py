"""Gets a photo ready for the model: upright, whole, and small enough to send."""

from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageOps

MEDIA_TYPES = {
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG": "image/png",
    b"RIFF": "image/webp",
    b"GIF8": "image/gif",
}
MAX_BYTES = 3_500_000  # base64 adds a third, and an image may take 5 MB of a request
LONGEST_SIDE = 2400  # enough to read small print; more only costs more
MAX_PIXELS = 100_000_000
ORIENTATION = 0x0112


class BadImage(ValueError):
    """The file can't be used; the message says why, for the person who sent it."""


def sniff_media_type(data: bytes) -> str | None:
    for magic, media in MEDIA_TYPES.items():
        if data.startswith(magic):
            if media == "image/webp" and data[8:12] != b"WEBP":
                return None
            return media
    return None


def prepare(data: bytes) -> tuple[bytes, str]:
    """Returns the image to send and its type. Phone photos are often over the limit, and stored
    sideways with a note on how to turn them that the model doesn't see."""
    media = sniff_media_type(data)
    if media is None:
        raise BadImage("not a JPEG, PNG, WebP or GIF image")
    try:
        with Image.open(BytesIO(data)) as im:
            if im.width * im.height > MAX_PIXELS:
                raise BadImage("the image has too many pixels")
            fits = len(data) <= MAX_BYTES and max(im.size) <= LONGEST_SIDE
            upright = im.getexif().get(ORIENTATION, 1) == 1
            im.draft("RGB", (LONGEST_SIDE, LONGEST_SIDE))  # JPEG only: decodes at a lower size, in less memory
            im.load()
            if fits and upright:
                return data, media
            turned = ImageOps.exif_transpose(im)
            turned.thumbnail((LONGEST_SIDE, LONGEST_SIDE), Image.Resampling.LANCZOS)
            out = BytesIO()
            _on_white(turned).save(out, "JPEG", quality=88)
            return out.getvalue(), "image/jpeg"
    except BadImage:
        raise
    except Exception as e:  # Pillow raises many kinds for a damaged file
        raise BadImage("the image is damaged") from e


def _on_white(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        page = Image.new("RGBA", im.size, "white")
        return Image.alpha_composite(page, im).convert("RGB")
    return im.convert("RGB")
