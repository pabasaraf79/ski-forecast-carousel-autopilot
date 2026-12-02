"""Public image hosting. Instagram downloads each image itself, so the URL must be reachable
from the internet *before* the Graph API call; a private or expired URL fails silently otherwise."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

import requests


class HostError(RuntimeError):
    pass


class ImageHost(Protocol):
    def upload(self, path: Path, key: str) -> str: ...


class DryRunHost:
    def __init__(self, base: str = "https://cdn.example.invalid") -> None:
        self.base = base.rstrip("/")

    def upload(self, path: Path, key: str) -> str:
        return f"{self.base}/{key}"


class S3Host:
    """S3 / Cloudflare R2 / any S3-compatible bucket fronted by a public base URL."""

    def __init__(self, bucket: str, public_base_url: str, *, prefix: str = "", client: Any | None = None) -> None:
        self.bucket, self.base, self.prefix = bucket, public_base_url.rstrip("/"), prefix.strip("/")
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            try:
                import boto3  # optional dependency, see requirements-optional.txt
            except ImportError as exc:
                raise HostError("boto3 is not installed (pip install boto3)") from exc
            self._client = boto3.client("s3")
        return self._client

    def upload(self, path: Path, key: str) -> str:
        full_key = f"{self.prefix}/{key}" if self.prefix else key
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=full_key, Body=Path(path).read_bytes(),
                ContentType="image/jpeg", CacheControl="public, max-age=31536000",
            )
        except Exception as exc:  # noqa: BLE001 - boto raises many types
            raise HostError(f"upload of {full_key} failed: {exc}") from exc
        return f"{self.base}/{full_key}"


def verify_image_url(url: str, session: Any | None = None, *, timeout: float = 15.0) -> None:
    """HEAD the URL the way Meta will fetch it: must be 200 and image/jpeg."""
    http = session or requests.Session()
    try:
        resp = http.head(url, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        raise HostError(f"{url} is not reachable: {exc}") from exc
    if resp.status_code != 200:
        raise HostError(f"{url} returned HTTP {resp.status_code}; Instagram could not fetch it either")
    content_type = resp.headers.get("Content-Type", "").lower()
    if "image/jpeg" not in content_type:
        raise HostError(f"{url} is served as {content_type or 'unknown'}; Instagram needs image/jpeg")
