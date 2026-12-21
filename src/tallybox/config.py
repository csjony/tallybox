"""Settings from the environment (set by Terraform for Lambda and the EC2 worker)."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    table: str
    bucket: str
    region: str
    model: str
    fallback_model: str
    review_below: float
    upload_url_seconds: int
    max_upload_bytes: int

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            table=os.environ["TALLYBOX_TABLE"],
            bucket=os.environ["TALLYBOX_BUCKET"],
            region=os.environ.get("AWS_REGION", "eu-west-1"),
            model=os.environ.get("TALLYBOX_MODEL", "anthropic.claude-opus-5-5"),
            fallback_model=os.environ.get("TALLYBOX_FALLBACK_MODEL", "anthropic.claude-opus-4-8"),
            review_below=float(os.environ.get("TALLYBOX_REVIEW_BELOW", "0.8")),
            upload_url_seconds=int(os.environ.get("TALLYBOX_UPLOAD_URL_SECONDS", "300")),
            max_upload_bytes=int(os.environ.get("TALLYBOX_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))),
        )
