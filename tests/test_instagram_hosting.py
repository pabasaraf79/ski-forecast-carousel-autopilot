import pytest
import requests

from conftest import FakeGraph, FakeResponse, ScriptedSession, graph_error
from ski_autopilot.hosting import HostError, S3Host, verify_image_url
from ski_autopilot.instagram import (AuthError, DryRunInstagram, InstagramClient, InstagramError, PublishError)

URLS = [f"https://cdn.example.com/2026-12-02/slide_{i}.jpg" for i in range(1, 9)]


def client(graph, **kw):
    clock = {"t": 0.0}
    kw.setdefault("sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    kw.setdefault("clock", lambda: clock["t"])
    return InstagramClient("178414", "SECRET-TOKEN", session=graph, **kw)


# ----------------------------------------------------------------------------- carousel flow
def test_full_carousel_flow_matches_the_documented_three_steps(graph):
    ig = client(graph)
    creation_id = ig.prepare_carousel(URLS, "caption text")
    post = ig.publish(creation_id)

    children = graph.posts("/media")[:8]
    assert [c[3]["image_url"] for c in children] == URLS
    assert all(c[3]["is_carousel_item"] is True for c in children)
    parent = graph.posts("/media")[8][3]
    assert parent == {"media_type": "CAROUSEL", "children": "c1,c2,c3,c4,c5,c6,c7,c8", "caption": "caption text"}
    assert len(graph.posts("/media_publish")) == 1 and graph.posts("/media_publish")[0][3] == {"creation_id": creation_id}
    assert post.media_id == "m1" and post.permalink.endswith("TEST123/")


def test_token_goes_in_the_header_never_the_url(graph):
    client(graph).prepare_carousel(URLS, "c")
    for method, path, params, body, headers in graph.calls:
        assert headers["Authorization"] == "Bearer SECRET-TOKEN"
        assert "SECRET-TOKEN" not in path and "SECRET-TOKEN" not in str(params) + str(body)


def test_waits_for_in_progress_containers(graph):
    graph.status_script["c9"] = ["IN_PROGRESS", "IN_PROGRESS", "FINISHED"]  # the carousel container
    sleeps = []
    ig = client(graph, sleep=sleeps.append)
    assert ig.prepare_carousel(URLS, "c") == "c9" and sleeps == [3.0, 3.0]


def test_container_error_and_timeout_raise_publish_error(graph):
    graph.status_script["c9"] = ["ERROR"]
    with pytest.raises(PublishError, match="ERROR"):
        client(graph).prepare_carousel(URLS, "c")
    stuck = FakeGraph()
    stuck.status_script["c1"] = ["IN_PROGRESS"]
    with pytest.raises(PublishError, match="still IN_PROGRESS"):
        client(stuck, poll_timeout=10).prepare_carousel(URLS, "c")


@pytest.mark.parametrize("n", [1, 11])
def test_carousel_size_limits(graph, n):
    with pytest.raises(PublishError, match="2-10"):
        client(graph).prepare_carousel(URLS[:1] * n, "c")
    assert graph.calls == []  # rejected before any API call is spent


# ----------------------------------------------------------------------------- failure handling
def test_transient_errors_are_retried_with_backoff(graph):
    graph.fail_next.append(("/media", graph_error(2, "Service temporarily unavailable", status=503)))
    sleeps = []
    client(graph, sleep=sleeps.append).create_image_container(URLS[0])
    assert sleeps == [2.0] and len(graph.posts("/media")) == 2  # first attempt failed, retry succeeded


def test_rate_limit_codes_are_treated_as_transient(graph):
    graph.fail_next.append(("/media", graph_error(4, "Application request limit reached")))
    assert client(graph).create_image_container(URLS[0]) == "c1"


def test_expired_token_fails_fast_as_auth_error(graph):
    graph.fail_next.append(("/media", graph_error(190, "Error validating access token: Session has expired")))
    with pytest.raises(AuthError, match="190"):
        client(graph).create_image_container(URLS[0])
    assert len(graph.calls) == 1  # not retried


def test_permission_errors_are_auth_errors(graph):
    graph.fail_next.append(("/media", graph_error(10, "Application does not have permission")))
    with pytest.raises(AuthError):
        client(graph).create_image_container(URLS[0])


def test_non_transient_api_error_is_not_retried(graph):
    graph.fail_next.append(("/media", graph_error(100, "Invalid parameter")))
    with pytest.raises(InstagramError) as info:
        client(graph).create_image_container(URLS[0])
    assert not info.value.transient and len(graph.calls) == 1


def test_network_errors_are_retried():
    class Flaky:
        def __init__(self):
            self.n = 0

        def request(self, *a, **k):
            self.n += 1
            if self.n < 3:
                raise requests.ConnectionError("reset")
            return FakeResponse(200, {"id": "c1"})

    flaky = Flaky()
    assert client(flaky).create_image_container(URLS[0]) == "c1" and flaky.n == 3


def test_publish_is_idempotent_when_container_already_published(graph):
    graph.status_script["c9"] = ["PUBLISHED"]
    post = client(graph).publish("c9")
    assert post.media_id is None and graph.posts("/media_publish") == []


def test_missing_permalink_does_not_fail_a_live_post(graph):
    graph.fail_next.append(("m1", graph_error(1, "temporary", status=500)))
    graph.fail_next.append(("m1", graph_error(1, "temporary", status=500)))
    graph.fail_next.append(("m1", graph_error(1, "temporary", status=500)))
    post = client(graph).publish("c9")
    assert post.media_id == "m1" and post.permalink is None


def test_dry_run_client_mirrors_the_interface(caplog):
    ig = DryRunInstagram("999")
    cid = ig.prepare_carousel(URLS, "c")
    assert ig.publish(cid).media_id == "DRY_RUN_MEDIA" and len(ig.calls) == 11


# ----------------------------------------------------------------------------- hosting
class FakeS3:
    def __init__(self):
        self.puts = []

    def put_object(self, **kw):
        self.puts.append(kw)


def test_s3_host_uploads_jpeg_with_content_type(tmp_path):
    f = tmp_path / "slide_1.jpg"
    f.write_bytes(b"\xff\xd8jpeg")
    s3 = FakeS3()
    url = S3Host("bucket", "https://cdn.example.com/", prefix="ski", client=s3).upload(f, "2026-12-02/slide_1.jpg")
    assert url == "https://cdn.example.com/ski/2026-12-02/slide_1.jpg"
    assert s3.puts[0]["ContentType"] == "image/jpeg" and s3.puts[0]["Key"] == "ski/2026-12-02/slide_1.jpg"


def test_s3_upload_failure_becomes_host_error(tmp_path):
    class Boom:
        def put_object(self, **kw):
            raise RuntimeError("AccessDenied")

    f = tmp_path / "a.jpg"
    f.write_bytes(b"x")
    with pytest.raises(HostError, match="AccessDenied"):
        S3Host("b", "https://x", client=Boom()).upload(f, "a.jpg")


@pytest.mark.parametrize("response,message", [
    (FakeResponse(200, headers={"Content-Type": "image/jpeg"}), None),
    (FakeResponse(403, headers={}), "HTTP 403"),
    (FakeResponse(200, headers={"Content-Type": "image/png"}), "image/jpeg"),
])
def test_verify_image_url(response, message):
    session = ScriptedSession([response])
    if message is None:
        verify_image_url("https://cdn/x.jpg", session)
    else:
        with pytest.raises(HostError, match=message):
            verify_image_url("https://cdn/x.jpg", session)
