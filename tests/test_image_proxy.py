"""Cover art is proxied, and only for what Narratarr itself rewrote (issue #24).

The complaint: Discover linked cover art straight at `i.omgwtfnzbs.org`, so a reader behind a VPN
still handed their real address to the indexer on every page.

The fix has to survive an uploader who controls the cover URL, so these tests pin the order of
defence rather than just the happy path: a URL without a valid signature is never fetched, a name
that resolves somewhere private is refused, a configured indexer is allowed on its own port only,
and every refusal looks the same from outside.
"""

import ipaddress
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from narratarr import api, config, imageproxy

INDEXER = "https://prowlarr.example.lan:9696"
IMAGE = "https://i.omgwtfnzbs.org/covers/dune.jpg"
PUBLIC_IP = "93.184.216.34"
METADATA_IP = "169.254.169.254"


@pytest.fixture(autouse=True)
def resolver(monkeypatch):
    """Every name resolves to a public address unless a test says otherwise."""

    def fake(host, port, *a, **kw):
        if host in _RESOLVES:
            ip = _RESOLVES[host]
        else:  # a literal address resolves to itself; a name resolves to somewhere public
            try:
                ipaddress.ip_address(host)
            except ValueError:
                ip = PUBLIC_IP
            else:
                ip = host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    _RESOLVES.clear()
    monkeypatch.setattr(imageproxy, "_RESOLVE", fake)
    imageproxy.clear_cache()
    yield
    imageproxy.clear_cache()


_RESOLVES: dict[str, str] = {}


def serve(handler):
    """Point the proxy's HTTP client at a test handler instead of the network."""
    imageproxy._TRANSPORT = httpx.MockTransport(handler)
    return handler


def binary(request, body=b"jpeg-data", content_type="image/jpeg", status=200, headers=None):
    return httpx.Response(status, content=body,
                          headers={"content-type": content_type, **(headers or {})})


def signed(url: str) -> dict:
    """The query parameters of the proxy path Narratarr would hand out for this URL."""
    path = imageproxy.proxied(url, from_indexer=True)
    return {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}


@pytest.fixture
def indexer_configured():
    config.update({"prowlarr_url": INDEXER, "prowlarr_api_key": "k"})
    imageproxy.clear_cache()
    yield


# ---- the rewrite ---------------------------------------------------------------------------


def test_an_indexer_image_host_is_rewritten_to_a_signed_proxy_path(indexer_configured):
    """The poster host is not the indexer API host, so `from_indexer` is what makes this work."""
    path = imageproxy.proxied(IMAGE, from_indexer=True)
    assert path.startswith("/api/image?url=")
    params = signed(IMAGE)
    assert params["url"] == IMAGE
    assert imageproxy.verified(params["url"], params["sig"])


def test_a_url_not_from_an_indexer_is_not_rewritten():
    """Nothing can widen the allowlist by asking nicely."""
    assert imageproxy.proxied(IMAGE) == IMAGE


def test_an_unrelated_host_is_left_alone():
    """openlibrary and archive.org art is not the indexer; it keeps its own URL."""
    url = "https://covers.openlibrary.org/b/id/123-L.jpg"
    assert imageproxy.proxied(url) == url


def test_a_missing_or_relative_url_is_untouched():
    assert imageproxy.proxied("") == ""
    assert imageproxy.proxied("/static/cover.png") == "/static/cover.png"


def test_a_literal_private_address_is_never_proxied():
    """An indexer result naming a metadata service is dropped before it reaches the browser."""
    assert imageproxy.proxied(f"http://{METADATA_IP}/latest/meta-data/", from_indexer=True) == ""
    assert imageproxy.proxied("http://192.168.1.1/router.png", from_indexer=True) == ""


def test_the_allowlist_is_host_and_port_from_configuration():
    config.update({
        "prowlarr_url": INDEXER,
        "torznab_url": "https://nzb.example.lan/torznab",
        "abb_base_url": "https://audiobookbay.example",
    })
    assert imageproxy.allowed_targets() == {
        ("prowlarr.example.lan", 9696),
        ("nzb.example.lan", 443),
        ("audiobookbay.example", 443),
    }


def test_nothing_configured_means_nothing_proxied():
    config.update({"prowlarr_url": "", "torznab_url": "", "abb_base_url": ""})
    assert imageproxy.allowed_targets() == set()
    assert imageproxy.proxied(IMAGE) == IMAGE


def test_a_non_ascii_host_is_not_a_crash():
    target = imageproxy.target_of("https://exämple.test/x.png")
    assert target is not None and target[0] == "exämple.test"
    assert imageproxy.proxied("https://exämple.test/x.png") == "https://exämple.test/x.png"


# ---- the signature is the authorisation ---------------------------------------------------


def test_an_unsigned_url_is_refused_without_touching_the_network(indexer_configured):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return binary(request)

    serve(handler)
    response = TestClient(api.app).get("/api/image", params={"url": IMAGE})

    assert response.status_code == 403
    assert calls == [], "an uninvited URL must not reach the network"


def test_a_signature_for_another_url_is_refused(indexer_configured):
    other = imageproxy.sign("https://i.omgwtfnzbs.org/other.jpg")
    response = TestClient(api.app).get("/api/image", params={"url": IMAGE, "sig": other})
    assert response.status_code == 403


def test_a_signed_url_works_without_a_cookie(indexer_configured):
    """An app signed in with an access token has no session cookie, and its covers must still load."""
    serve(lambda request: binary(request, content_type="image/webp"))
    response = TestClient(api.app).get("/api/image", params=signed(IMAGE))
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"


# ---- what may be fetched ------------------------------------------------------------------


def test_a_name_that_resolves_to_loopback_is_refused(indexer_configured):
    _RESOLVES["i.omgwtfnzbs.org"] = "127.0.0.1"
    calls = []
    serve(lambda request: (calls.append(str(request.url)), binary(request))[1])

    response = TestClient(api.app).get("/api/image", params=signed(IMAGE))

    assert response.status_code == 403
    assert calls == []


def test_a_name_that_resolves_to_a_metadata_service_is_refused(indexer_configured):
    _RESOLVES["i.omgwtfnzbs.org"] = METADATA_IP
    serve(lambda request: binary(request))
    assert TestClient(api.app).get("/api/image", params=signed(IMAGE)).status_code == 403


def test_any_private_address_in_the_answer_is_enough_to_refuse(indexer_configured):
    """A name with one public and one private address is a rebinding trick, not a cover host."""
    _RESOLVES["i.omgwtfnzbs.org"] = PUBLIC_IP

    def fake(host, port, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", port))]

    imageproxy._RESOLVE = fake
    serve(lambda request: binary(request))
    assert TestClient(api.app).get("/api/image", params=signed(IMAGE)).status_code == 403


def test_a_configured_indexer_on_another_port_is_refused(indexer_configured):
    """The allowlist compares ports: `localhost:9696` does not authorise `localhost:22`."""
    _RESOLVES["localhost"] = "127.0.0.1"
    config.update({"prowlarr_url": "http://localhost:9696"})
    url = "http://localhost:22/ssh.png"
    response = TestClient(api.app).get("/api/image", params={"url": url, "sig": imageproxy.sign(url)})
    assert response.status_code == 403


def test_a_configured_indexer_on_its_own_port_is_allowed(indexer_configured):
    """A LAN indexer is the normal case: an admin entered it, so its private address is fine."""
    _RESOLVES["localhost"] = "127.0.0.1"
    config.update({"prowlarr_url": "http://localhost:9696"})
    url = "http://localhost:9696/cover.png"
    serve(lambda request: binary(request))
    response = TestClient(api.app).get("/api/image", params={"url": url, "sig": imageproxy.sign(url)})
    assert response.status_code == 200


# ---- the endpoint -------------------------------------------------------------------------


def test_the_endpoint_streams_the_image_with_its_content_type(indexer_configured):
    serve(lambda request: binary(request, content_type="image/webp"))

    response = TestClient(api.app).get("/api/image", params=signed(IMAGE))

    assert response.status_code == 200
    assert response.content == b"jpeg-data"
    assert response.headers["content-type"] == "image/webp"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, max-age=86400"


def test_a_redirect_to_a_private_address_is_refused(indexer_configured):
    def handler(request):
        if request.url.path == "/covers/dune.jpg":
            return httpx.Response(302, headers={"location": f"http://{METADATA_IP}/secret"})
        return binary(request)

    serve(handler)
    assert TestClient(api.app).get("/api/image", params=signed(IMAGE)).status_code == 403


def test_a_redirect_within_the_allowlist_is_followed(indexer_configured):
    def handler(request):
        if request.url.path == "/covers/dune.jpg":
            return httpx.Response(302, headers={"location": "https://i.omgwtfnzbs.org/real.jpg"})
        return binary(request, content_type="image/png")

    serve(handler)
    response = TestClient(api.app).get("/api/image", params=signed(IMAGE))

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def test_a_non_image_response_is_refused(indexer_configured):
    serve(lambda request: binary(request, body=b"<html>", content_type="text/html"))
    assert TestClient(api.app).get("/api/image", params=signed(IMAGE)).status_code == 502


def test_an_oversized_image_is_refused(indexer_configured):
    serve(lambda request: binary(request, body=b"x" * (imageproxy.MAX_BYTES + 1)))
    assert TestClient(api.app).get("/api/image", params=signed(IMAGE)).status_code == 502


def test_an_upstream_error_is_a_502_not_a_500(indexer_configured):
    serve(lambda request: binary(request, body=b"", status=503))
    assert TestClient(api.app).get("/api/image", params=signed(IMAGE)).status_code == 502


def test_a_refusal_says_nothing_about_the_upstream(indexer_configured):
    """No status code, no body, no address: a refusal must not double as a port scanner."""
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return binary(request, body=b"internal error: nginx at 10.0.0.9", status=500)

    serve(handler)
    response = TestClient(api.app).get("/api/image", params=signed(IMAGE))

    assert response.status_code == 502
    assert imageproxy.FAILED in response.text
    for leak in ("500", "nginx", "10.0.0.9", "i.omgwtfnzbs.org"):
        assert leak not in response.text


def test_a_missing_url_parameter_is_refused():
    assert TestClient(api.app).get("/api/image").status_code == 403


# ---- cache limits -------------------------------------------------------------------------


def test_a_repeat_request_comes_from_the_cache(indexer_configured):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return binary(request)

    serve(handler)
    client = TestClient(api.app)
    assert client.get("/api/image", params=signed(IMAGE)).status_code == 200
    assert client.get("/api/image", params=signed(IMAGE)).status_code == 200
    assert len(calls) == 1, "the same cover is not fetched twice"


def test_the_cache_is_bounded_by_bytes_not_only_entries():
    assert imageproxy.MAX_CACHE_BYTES == 64 * 1024 * 1024
    assert imageproxy.MAX_CACHE_BYTES < imageproxy.MAX_ENTRIES * imageproxy.MAX_BYTES


# ---- the address rules, unit-level --------------------------------------------------------


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.1",
                               "169.254.169.254", "::1", "fe80::1", "0.0.0.0", "100.64.0.1"])
def test_private_and_special_addresses_are_not_public(ip):
    assert imageproxy._public(ip) is False


@pytest.mark.parametrize("ip", [PUBLIC_IP, "8.8.8.8", "2606:4700:4700::1111"])
def test_internet_addresses_are_public(ip):
    assert imageproxy._public(ip) is True


def test_an_ipv4_mapped_ipv6_address_is_judged_as_ipv4():
    assert imageproxy._public("::ffff:127.0.0.1") is False
    assert imageproxy._public("::ffff:8.8.8.8") is True
