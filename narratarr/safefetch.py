"""Fetching a cover from an address someone else picked, without letting it point at the user's network.

Cover addresses come from indexer posts (anyone who uploads to AudiobookBay picks their own), catalogs
and saved book records. Fetched blindly, one could make Narratarr send requests to the router, the NAS
or a cloud metadata service. So every hop must resolve only to public internet addresses, redirects are
followed by hand and checked the same way, and the address actually connected to is checked again
before anything is read, which also catches DNS that changes its answer between the check and the
connection.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
import urllib.request
from urllib.parse import urljoin, urlparse

import httpx

MAX_REDIRECTS = 5
TIMEOUT = 20  # seconds per read
DEADLINE = 60  # seconds for the whole fetch, redirects included


def _public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def host_is_public(host: str) -> bool:
    """Whether every address this name resolves to is out on the internet."""
    if not host:
        return False
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return False
    return bool(found) and all(_public(a) for a in found)


def _proxied(url: str) -> bool:
    return urlparse(url).scheme in urllib.request.getproxies()


def _peer_ok(resp: httpx.Response, url: str) -> bool:
    """The address the connection really went to. Through a proxy that's the proxy, so it isn't judged."""
    stream = resp.extensions.get("network_stream")
    if stream is None or _proxied(url):
        return True
    peer = stream.get_extra_info("server_addr")
    return not peer or _public(peer[0])


def _image_type(resp: httpx.Response) -> str:
    kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    return kind if kind.startswith("image/") and "svg" not in kind else ""


def _usable(url: str) -> str:
    parts = urlparse(url)
    return parts.hostname or "" if parts.scheme in ("http", "https") else ""


async def fetch_image(url: str, max_bytes: int, transport: httpx.AsyncBaseTransport | None = None) -> tuple[bytes, str] | None:
    """(picture, content type), or None for anything that isn't a public picture of a sensible size.

    A test transport isn't the network, so its fake hosts aren't looked up."""
    checking = transport is None
    try:
        return await asyncio.wait_for(_fetch(url, max_bytes, transport, checking), DEADLINE)
    except (httpx.HTTPError, asyncio.TimeoutError, OSError):
        return None


async def _fetch(url: str, max_bytes: int, transport, checking: bool) -> tuple[bytes, str] | None:
    async with httpx.AsyncClient(follow_redirects=False, timeout=TIMEOUT, transport=transport) as client:
        for _ in range(MAX_REDIRECTS + 1):
            host = _usable(url)
            if not host or (checking and not await asyncio.to_thread(host_is_public, host)):
                return None
            async with client.stream("GET", url) as resp:
                if checking and not _peer_ok(resp, url):
                    return None
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                kind = _image_type(resp)
                if not resp.is_success or not kind:
                    return None
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes(1 << 16):
                    size += len(chunk)
                    if size > max_bytes:
                        return None
                    chunks.append(chunk)
                return (b"".join(chunks), kind) if size else None
    return None


def fetch_image_sync(url: str, max_bytes: int) -> tuple[bytes, str] | None:
    """The same, for code already running in a thread (Tidy)."""
    started = time.monotonic()
    try:
        with httpx.Client(follow_redirects=False, timeout=TIMEOUT) as client:
            for _ in range(MAX_REDIRECTS + 1):
                host = _usable(url)
                if not host or not host_is_public(host):
                    return None
                with client.stream("GET", url) as resp:
                    if not _peer_ok(resp, url):
                        return None
                    if resp.is_redirect:
                        url = urljoin(url, resp.headers.get("location", ""))
                        continue
                    kind = _image_type(resp)
                    if not resp.is_success or not kind:
                        return None
                    chunks, size = [], 0
                    for chunk in resp.iter_bytes(1 << 16):
                        size += len(chunk)
                        if size > max_bytes or time.monotonic() - started > DEADLINE:
                            return None
                        chunks.append(chunk)
                    return (b"".join(chunks), kind) if size else None
    except (httpx.HTTPError, OSError):
        return None
    return None
