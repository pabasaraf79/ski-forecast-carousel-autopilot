"""Official Instagram Graph API carousel publishing (no browser bots, no scraping).

Flow, per Meta's Content Publishing docs:
  1. POST /{ig-user-id}/media  image_url=<public JPEG> is_carousel_item=true   (once per slide, 2-10 items)
  2. POST /{ig-user-id}/media  media_type=CAROUSEL children=<ids> caption=...   (the carousel container)
  3. GET  /{container-id}?fields=status_code   until FINISHED
  4. POST /{ig-user-id}/media_publish  creation_id=<carousel container id>

Meta fetches the images itself, so they must already be on a publicly reachable URL (see hosting.py).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import requests

from .retry import retry

log = logging.getLogger(__name__)

TRANSIENT_CODES = {1, 2, 4, 17, 32, 341, 613}  # unknown/temporary + the rate-limit family
AUTH_CODES = {102, 190}  # session / access token invalid or expired
MIN_ITEMS, MAX_ITEMS = 2, 10  # Instagram carousel limits


class InstagramError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, subcode: int | None = None,
                 http_status: int | None = None, transient: bool = False, trace: str | None = None) -> None:
        super().__init__(message)
        self.code, self.subcode, self.http_status = code, subcode, http_status
        self.transient, self.trace = transient, trace


class AuthError(InstagramError):
    """Token expired/invalid or a permission is missing. Never retried: a human has to fix it."""


class PublishError(InstagramError):
    """A container ended in ERROR/EXPIRED or never finished processing."""


@dataclass
class PublishedPost:
    media_id: str | None
    permalink: str | None
    creation_id: str


def _error_from(path: str, status: int, err: dict[str, Any]) -> InstagramError:
    code, subcode = err.get("code"), err.get("error_subcode")
    message = err.get("message") or f"HTTP {status}"
    text = f"{path}: {message} (code={code}, subcode={subcode}, http={status})"
    trace = err.get("fbtrace_id")
    if code in AUTH_CODES or code == 10 or (isinstance(code, int) and 200 <= code < 300):
        return AuthError(text, code=code, subcode=subcode, http_status=status, trace=trace)
    transient = bool(err.get("is_transient")) or code in TRANSIENT_CODES or status >= 500
    return InstagramError(text, code=code, subcode=subcode, http_status=status, transient=transient, trace=trace)


class InstagramClient:
    def __init__(
        self,
        ig_user_id: str,
        access_token: str,
        *,
        host: str = "https://graph.facebook.com",
        version: str = "v22.0",
        session: Any | None = None,
        timeout: float = 30.0,
        attempts: int = 3,
        poll_interval: float = 3.0,
        poll_timeout: float = 120.0,
        sleep=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self.ig_user_id, self._token = ig_user_id, access_token
        self.host, self.version = host.rstrip("/"), version
        self.session = session or requests.Session()
        self.timeout, self.attempts = timeout, attempts
        self.poll_interval, self.poll_timeout = poll_interval, poll_timeout
        self.sleep, self.clock = sleep, clock

    # ------------------------------------------------------------------ transport
    def _call(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> dict[str, Any]:
        url = f"{self.host}/{self.version}/{path.lstrip('/')}"

        def once() -> dict[str, Any]:
            try:
                resp = self.session.request(
                    method, url, params=params, json=body,
                    headers={"Authorization": f"Bearer {self._token}"},  # header, so tokens never land in URLs/logs
                    timeout=self.timeout,
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise InstagramError(f"{path}: network error: {exc}", transient=True) from exc
            try:
                payload = resp.json()
            except ValueError:
                payload = {}
            err = payload.get("error") if isinstance(payload, dict) else None
            if resp.status_code >= 400 or err:
                raise _error_from(path, resp.status_code, err or {})
            return payload

        return retry(once, attempts=self.attempts, base_delay=2.0, sleep=self.sleep,
                     is_retryable=lambda e: isinstance(e, InstagramError) and e.transient)

    # ------------------------------------------------------------------ steps
    def create_image_container(self, image_url: str) -> str:
        return self._call("POST", f"{self.ig_user_id}/media",
                          body={"image_url": image_url, "is_carousel_item": True})["id"]

    def create_carousel_container(self, children: list[str], caption: str) -> str:
        return self._call("POST", f"{self.ig_user_id}/media",
                          body={"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption})["id"]

    def container_status(self, container_id: str) -> str:
        return self._call("GET", container_id, params={"fields": "status_code"}).get("status_code", "UNKNOWN")

    def wait_until_ready(self, container_id: str) -> str:
        deadline = self.clock() + self.poll_timeout
        while True:
            status = self.container_status(container_id)
            if status in {"FINISHED", "PUBLISHED"}:
                return status
            if status in {"ERROR", "EXPIRED"}:
                raise PublishError(f"container {container_id} ended in status {status}")
            if self.clock() >= deadline:
                raise PublishError(f"container {container_id} still {status} after {self.poll_timeout:.0f}s")
            self.sleep(self.poll_interval)

    def prepare_carousel(self, image_urls: list[str], caption: str) -> str:
        """Steps 1-3. Returns the carousel container id, ready to publish."""
        if not MIN_ITEMS <= len(image_urls) <= MAX_ITEMS:
            raise PublishError(f"a carousel needs {MIN_ITEMS}-{MAX_ITEMS} images, got {len(image_urls)}")
        children: list[str] = []
        for n, url in enumerate(image_urls, start=1):
            child = self.create_image_container(url)
            log.info("child container %d/%d created", n, len(image_urls))
            children.append(child)
        for child in children:  # Meta processes asynchronously; do not build the parent on unfinished children
            self.wait_until_ready(child)
        creation_id = self.create_carousel_container(children, caption)
        self.wait_until_ready(creation_id)
        return creation_id

    def publish(self, creation_id: str) -> PublishedPost:
        """Step 4. Safe to call again after a crash: an already-published container is not re-published."""
        status = self.container_status(creation_id)
        if status == "PUBLISHED":
            log.warning("container %s was already published; not publishing again", creation_id)
            return PublishedPost(None, None, creation_id)
        if status != "FINISHED":
            self.wait_until_ready(creation_id)
        media_id = self._call("POST", f"{self.ig_user_id}/media_publish", body={"creation_id": creation_id})["id"]
        permalink = None
        try:
            permalink = self._call("GET", media_id, params={"fields": "permalink"}).get("permalink")
        except InstagramError as exc:  # the post is live; a missing link must not look like a failure
            log.warning("posted, but could not read the permalink: %s", exc)
        return PublishedPost(media_id, permalink, creation_id)


class DryRunInstagram:
    """Same interface, no network: logs the exact calls the live client would make."""

    def __init__(self, ig_user_id: str = "<IG_USER_ID>") -> None:
        self.ig_user_id = ig_user_id
        self.calls: list[str] = []

    def _log(self, text: str) -> None:
        self.calls.append(text)
        log.info("[dry-run] %s", text)

    def prepare_carousel(self, image_urls: list[str], caption: str) -> str:
        if not MIN_ITEMS <= len(image_urls) <= MAX_ITEMS:
            raise PublishError(f"a carousel needs {MIN_ITEMS}-{MAX_ITEMS} images, got {len(image_urls)}")
        for n, url in enumerate(image_urls, start=1):
            self._log(f"POST /{self.ig_user_id}/media image_url={url} is_carousel_item=true  -> child {n}/{len(image_urls)}")
        self._log(f"POST /{self.ig_user_id}/media media_type=CAROUSEL children=<{len(image_urls)} ids> caption=<{len(caption)} chars>")
        self._log("GET  /<carousel-container>?fields=status_code  -> FINISHED")
        return "DRY_RUN_CONTAINER"

    def container_status(self, container_id: str) -> str:
        return "FINISHED"

    def publish(self, creation_id: str) -> PublishedPost:
        self._log(f"POST /{self.ig_user_id}/media_publish creation_id={creation_id}")
        return PublishedPost("DRY_RUN_MEDIA", None, creation_id)
