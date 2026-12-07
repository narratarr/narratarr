"""Cover downloads only ever reach public internet addresses, however the address is dressed up."""

import socket

import httpx
import pytest

from narratarr import safefetch, tidy

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 100


@pytest.mark.parametrize("address, public", [
    ("8.8.8.8", True),
    ("2606:4700:4700::1111", True),
    ("127.0.0.1", False),
    ("10.0.0.5", False),
    ("192.168.1.10", False),
    ("172.16.0.1", False),
    ("169.254.169.254", False),  # cloud metadata
    ("100.64.0.1", False),  # carrier-grade NAT, Tailscale
    ("0.0.0.0", False),
    ("::1", False),
    ("fe80::1%en0", False),
    ("fd00::1", False),
    ("::ffff:127.0.0.1", False),  # IPv4 wearing IPv6 clothes
    ("::ffff:8.8.8.8", True),
    ("not an address", False),
])
def test_public(address, public):
    assert safefetch._public(address) is public


def test_a_name_must_resolve_only_to_public_addresses(monkeypatch):
    answers = {"good.example": ["8.8.8.8"], "mixed.example": ["8.8.8.8", "10.0.0.1"], "local.example": ["127.0.0.1"]}

    def lookup(host, *a, **k):
        if host not in answers:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in answers[host]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    assert safefetch.host_is_public("good.example")
    assert not safefetch.host_is_public("mixed.example")
    assert not safefetch.host_is_public("local.example")
    assert not safefetch.host_is_public("nowhere.example")
    assert not safefetch.host_is_public("")


@pytest.mark.parametrize("url", ["http://127.0.0.1/c.jpg", "http://localhost:8080/c.jpg", "http://[::1]/c.jpg",
                                 "http://169.254.169.254/latest/meta-data/", "http://10.0.0.2/c.jpg",
                                 "file:///etc/passwd", "ftp://example.com/c.jpg", "http:///c.jpg"])
async def test_private_and_odd_addresses_are_never_fetched(url, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("no request should be made")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    assert await safefetch.fetch_image(url, 1 << 20) is None
    assert safefetch.fetch_image_sync(url, 1 << 20) is None


class Hosts(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """A pretend internet. Lookups are pinned in the test, so the real checks run against these hosts."""

    def __init__(self, routes):
        self.routes, self.asked = routes, []

    def _answer(self, request):
        self.asked.append(str(request.url))
        return self.routes[str(request.url)]()

    def handle_request(self, request):
        return self._answer(request)

    async def handle_async_request(self, request):
        return self._answer(request)


@pytest.fixture
def internet(monkeypatch):
    def lookup(host, *a, **k):
        known = {"cdn.example": "93.184.216.34", "evil.example": "93.184.216.35", "rebind.example": "192.168.1.1"}
        ip = known.get(host, host)  # a bare address resolves to itself
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    def use(routes):
        hosts = Hosts(routes)
        real_async, real_sync = httpx.AsyncClient.__init__, httpx.Client.__init__
        monkeypatch.setattr(httpx.AsyncClient, "__init__", lambda self, **k: real_async(self, **{**k, "transport": hosts}))
        monkeypatch.setattr(httpx.Client, "__init__", lambda self, **k: real_sync(self, **{**k, "transport": hosts}))
        return hosts

    return use


@pytest.mark.parametrize("sync", [False, True])
async def test_a_redirect_to_the_local_network_is_not_followed(internet, sync):
    hosts = internet({
        "https://evil.example/c.jpg": lambda: httpx.Response(302, headers={"location": "http://rebind.example/admin"}),
        "http://rebind.example/admin": lambda: httpx.Response(200, headers={"content-type": "image/png"}, content=PNG),
    })
    url = "https://evil.example/c.jpg"
    got = safefetch.fetch_image_sync(url, 1 << 20) if sync else await safefetch.fetch_image(url, 1 << 20)
    assert got is None
    assert hosts.asked == [url]


@pytest.mark.parametrize("sync", [False, True])
async def test_a_public_picture_is_fetched_through_redirects(internet, sync):
    internet({
        "https://evil.example/c.jpg": lambda: httpx.Response(301, headers={"location": "/real.png"}),
        "https://evil.example/real.png": lambda: httpx.Response(302, headers={"location": "https://cdn.example/x.png"}),
        "https://cdn.example/x.png": lambda: httpx.Response(200, headers={"content-type": "image/png"}, content=PNG),
    })
    url = "https://evil.example/c.jpg"
    got = safefetch.fetch_image_sync(url, 1 << 20) if sync else await safefetch.fetch_image(url, 1 << 20)
    assert got == (PNG, "image/png")


@pytest.mark.parametrize("response", [
    lambda: httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>"),
    lambda: httpx.Response(200, headers={"content-type": "image/svg+xml"}, content=b"<svg/>"),  # scripts inside
    lambda: httpx.Response(200, headers={"content-type": "image/png"}, content=PNG * 100),  # too big
    lambda: httpx.Response(404, headers={"content-type": "image/png"}, content=PNG),
    lambda: httpx.Response(200, headers={"content-type": "image/png"}, content=b""),
])
async def test_only_a_sensible_picture_is_kept(internet, response):
    internet({"https://cdn.example/x": response})
    assert await safefetch.fetch_image("https://cdn.example/x", 5000) is None
    assert safefetch.fetch_image_sync("https://cdn.example/x", 5000) is None


async def test_endless_redirects_stop(internet):
    internet({"https://cdn.example/loop": lambda: httpx.Response(302, headers={"location": "/loop"})})
    assert await safefetch.fetch_image("https://cdn.example/loop", 1 << 20) is None


def test_tidy_saves_the_cover_it_was_given(internet, tmp_path):
    internet({"https://cdn.example/x.png": lambda: httpx.Response(200, headers={"content-type": "image/png"}, content=PNG)})
    tidy._download_cover("https://cdn.example/x.png", tmp_path)
    assert (tmp_path / "cover.png").read_bytes() == PNG
    tidy._download_cover("http://127.0.0.1/y.jpg", tmp_path)
    assert not (tmp_path / "cover.jpg").exists()
