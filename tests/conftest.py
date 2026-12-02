"""Shared fakes. Nothing in the test-suite touches the network."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "samples" / "nws_gridpoint_SLC_113_169_captured_2026-12-02.json"
NOW = datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc)  # 06:00 Mountain on Wed Dec 2


class FakeResponse:
    def __init__(self, status: int = 200, payload=None, headers=None, text: str = "") -> None:
        self.status_code, self._payload, self.headers, self.text = status, payload, headers or {}, text

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


class ScriptedSession:
    """Returns queued responses in order (or raises queued exceptions) for get/post/head."""

    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def _next(self, kind: str, url: str, **kw):
        self.calls.append((kind, url, kw))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kw):
        return self._next("GET", url, **kw)

    def post(self, url, **kw):
        return self._next("POST", url, **kw)

    def head(self, url, **kw):
        return self._next("HEAD", url, **kw)


class FakeGraph:
    """In-memory stand-in for the Instagram Graph API (same shape as ``requests.Session.request``)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, dict | None, dict | None]] = []
        self.status_script: dict[str, list[str]] = {}  # container id -> statuses returned in order
        self.fail_next: list[tuple[str, FakeResponse]] = []  # (path substring, response) consumed once
        self._n = 0

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split("/v22.0/", 1)[1]
        self.calls.append((method, path, params, json, headers))
        for i, (needle, response) in enumerate(self.fail_next):
            if needle in path:
                self.fail_next.pop(i)
                return response
        if method == "POST" and path.endswith("/media_publish"):
            return FakeResponse(200, {"id": "m1"})
        if method == "POST" and path.endswith("/media"):
            self._n += 1
            return FakeResponse(200, {"id": f"c{self._n}"})
        if method == "GET" and params and params.get("fields") == "status_code":
            seq = self.status_script.setdefault(path, ["FINISHED"])
            return FakeResponse(200, {"status_code": seq.pop(0) if len(seq) > 1 else seq[0]})
        if method == "GET" and params and params.get("fields") == "permalink":
            return FakeResponse(200, {"permalink": "https://www.instagram.com/p/TEST123/"})
        return FakeResponse(404, {"error": {"message": "unhandled in fake", "code": 100}})

    # helpers for assertions
    def posts(self, suffix: str):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith(suffix)]


def graph_error(code: int, message: str = "boom", status: int = 400, **extra) -> FakeResponse:
    return FakeResponse(status, {"error": {"message": message, "code": code, **extra}})


@pytest.fixture
def graph() -> FakeGraph:
    return FakeGraph()
