"""Fetch indexer-hosted images through Narratarr so the browser never talks to the indexer.

Issue #24: cover art was linked straight at the indexer's image host
(i.omgwtfnzbs.org and friends), so a reader's own address was handed to a third party on every
Discover page. The indexer already knows Narratarr's address; it has no business knowing the
reader's.

Because whoever uploads a release chooses its cover URL, a proxy that fetches what it is told is a
hole: `http://169.254.169.254/...` (cloud metadata) and `http://192.168.1.1/...` are one upload
away, and a hostname an attacker controls can resolve to a public address when checked and to
127.0.0.1 when connected to. So a proxy URL only works if Narratarr signed it, the target is an
address an admin configured *or* a public one, and the connection goes to the address that was
checked rather than to the name.

Three parts, in order of what stops what:

* **The signature.** Only URLs this process rewrote carry a valid `sig`, so a hand-written
  `?url=` is refused without a DNS lookup. It is an authorisation in its own right: `/api/image`
  does not need a signed-in session, which is what lets an app with an access token load covers.
* **The address check.** Every address a name resolves to must be public, unless the host and port
  are an indexer an admin configured (a LAN indexer is the normal case). A name that resolves to
  something private is refused, whichever record said so.
* **Pinning.** The request goes to the checked address, with the original name in the `Host`
  header and in TLS SNI, so there is no second lookup for DNS to lie to. This is what closes
  rebinding rather than just narrowing it.

ponytail: in-memory cache, bounded by entries and by total bytes, 24 hours. A cover is a few tens
of KB and the same art is requested on every page, so this removes the repeat traffic that matters.
A disk cache is the next step if restarts start showing cold-page flicker; nothing else about this
design changes.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import os
import socket
import time
import weakref
from collections import OrderedDict
from secrets import token_bytes
from typing import TYPE_CHECKING
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpx

from . import config

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .config import Settings

MAX_BYTES = 5 * 1024 * 1024
MAX_ENTRIES = 128
# Covers add up: a listener can ask for as many variations as they like, so the cache is bounded by
# size as well as by count (128 x 5 MB would otherwise be 640 MB).
MAX_CACHE_BYTES = 64 * 1024 * 1024
# How many covers are fetched from the network at once. A browser opens ~6 connections per host,
# so a page still fills; this only stops a flood of distinct URLs from piling up.
MAX_PARALLEL = 8
TTL_SECONDS = 24 * 60 * 60
MAX_HOPS = 3
TIMEOUT = 10.0  # per connect / read / write
# The per-operation timeout above does not stop a host that dribbles a byte a second forever.
TOTAL_TIMEOUT = 20.0
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/avif")

# What a refusal says. Nothing about the upstream: no status code, no body, no address, so this
# cannot be used to find out what is listening where.
REFUSED = "That image can't be fetched through Narratarr."
FAILED = "That image couldn't be fetched."

# Test seams: a transport here replaces the network, a resolver replaces DNS.
_TRANSPORT: httpx.AsyncBaseTransport | None = None
_RESOLVE = socket.getaddrinfo

_CACHE: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
_CACHE_BYTES = 0

_SLOTS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

# Sources whose results are indexers. Art from these is what issue #24 is about: the indexer
# hands back a poster URL on its own image host, which is a different host to the indexer API.
INDEXER_SOURCES = ("prowlarr", "torznab", "audiobookbay")


class NotAllowed(Exception):
    """This URL is not one Narratarr agreed to fetch."""


class Failed(Exception):
    """The fetch failed, or what came back was not an image."""


# ---- the signature -------------------------------------------------------------------------


def _key() -> bytes:
    """The key proxy URLs are signed with, from the data directory or `NARRATARR_PROXY_KEY`.

    Kept on disk so a restart does not invalidate the covers browsers have just cached.
    """
    global _KEY
    if not _KEY:
        env = os.environ.get("NARRATARR_PROXY_KEY", "")
        if env:
            _KEY = env.encode()
        else:
            path = config.DATA_DIR / "image-proxy.key"
            try:
                _KEY = path.read_bytes()
            except OSError:
                _KEY = token_bytes(32)
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(_KEY)
                except OSError:
                    pass  # read-only data dir: the key lasts until the next restart, and covers reload
    return _KEY


_KEY = b""


def sign(url: str) -> str:
    """The signature that says Narratarr built this proxy URL."""
    return hmac.new(_key(), url.encode(), hashlib.sha256).hexdigest()[:32]


def verified(url: str, sig: str) -> bool:
    return bool(url and sig) and hmac.compare_digest(sign(url), sig)


# ---- what may be fetched ------------------------------------------------------------------


def target_of(url: str) -> tuple[str, int] | None:
    """(hostname lowercased, port) for an http(s) URL, else None. The default port counts."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme.lower() not in ("http", "https") or not host:
            return None
        return host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return None


def _public(ip: str) -> bool:
    """An address on the internet, as opposed to this machine, its network, or a cloud metadata
    service. `is_global` is the standard library's list of all of the above."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_global


def allowed_targets(settings: Settings | None = None) -> set[tuple[str, int]]:
    """Host *and port* pairs an admin configured: their indexers. These may be on a home network."""
    if settings is None:
        settings = config.load()
    targets = {
        target_of(getattr(settings, key, "") or "")
        for key in ("prowlarr_url", "torznab_url", "abb_base_url")
    }
    return {t for t in targets if t}


def proxied(url: str, settings: Settings | None = None, *, from_indexer: bool = False) -> str:
    """The signed proxy path for an image URL, otherwise the URL unchanged.

    `from_indexer` says the URL came back in an indexer's own response. That is what makes the
    indexer's separate image host (i.omgwtfnzbs.org and friends) proxied as well: the signature
    is what limits the proxy to URLs Narratarr itself handed out, and the address check in
    `fetch` is what limits it to hosts on the internet.
    """
    if not url or not url.startswith(("http://", "https://")):
        return url
    target = target_of(url)
    if target is None:
        return url
    if target in allowed_targets(settings) or from_indexer:
        try:  # an address that is this machine or a cloud metadata service is no cover: drop it
            literal = ipaddress.ip_address(target[0])
        except ValueError:
            literal = None
        if literal is not None and not _public(str(literal)):
            return ""
        return f"/api/image?url={quote(url, safe='')}&sig={sign(url)}"
    return url


# ---- the cache ----------------------------------------------------------------------------


def _cached(url: str) -> tuple[bytes, str] | None:
    hit = _CACHE.get(url)
    if not hit:
        return None
    body, content_type, stored_at = hit
    if time.time() - stored_at > TTL_SECONDS:
        _drop(url)
        return None
    _CACHE.move_to_end(url)
    return body, content_type


def _drop(url: str) -> None:
    global _CACHE_BYTES
    hit = _CACHE.pop(url, None)
    if hit:
        _CACHE_BYTES -= len(hit[0])


def _store(url: str, body: bytes, content_type: str) -> None:
    global _CACHE_BYTES
    _drop(url)
    _CACHE[url] = (body, content_type, time.time())
    _CACHE_BYTES += len(body)
    while _CACHE and (len(_CACHE) > MAX_ENTRIES or _CACHE_BYTES > MAX_CACHE_BYTES):
        _url, oldest = _CACHE.popitem(last=False)
        _CACHE_BYTES -= len(oldest[0])


def clear_cache() -> None:
    global _CACHE_BYTES
    _CACHE.clear()
    _CACHE_BYTES = 0


def _slots() -> asyncio.Semaphore:
    """Cap how many covers are fetched at once, one semaphore per event loop.

    An asyncio primitive cannot be used from two loops, and the tests run a request in a fresh
    loop each time; a server has one loop, so in production this is a single semaphore.
    """
    loop = asyncio.get_running_loop()
    sem = _SLOTS.get(loop)
    if sem is None:
        sem = _SLOTS[loop] = asyncio.Semaphore(MAX_PARALLEL)
    return sem


# ---- the fetch ----------------------------------------------------------------------------


async def _addresses(host: str, port: int) -> list[str]:
    """Every address a name resolves to. All of them are checked, not just the first."""
    try:
        infos = await asyncio.to_thread(_RESOLVE, host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    seen: list[str] = []
    for info in infos:
        ip = str(info[4][0]).split("%", 1)[0]
        if ip not in seen:
            seen.append(ip)
    return seen


async def _pinned(url: str, allowed: set[tuple[str, int]]) -> tuple[str, dict, dict]:
    """Where to actually send this request: the checked address, with the hostname kept.

    Returns (url pointed at an address, extra headers, httpx extensions). Checking the address and
    then connecting to it is what makes the check mean something: a name that resolves to
    127.0.0.1 when checked cannot resolve somewhere else when connected to.
    """
    target = target_of(url)
    if target is None:
        raise NotAllowed(REFUSED)
    host, port = target
    addresses = await _addresses(host, port)
    if not addresses:
        raise Failed(FAILED)
    if target not in allowed:  # not an indexer an admin configured, so it must be public
        if not all(_public(ip) for ip in addresses):
            raise NotAllowed(REFUSED)
    ip = addresses[0]
    parsed = urlsplit(url)
    host_header = f"[{host}]" if ":" in host else host
    if port != (443 if parsed.scheme.lower() == "https" else 80):
        host_header = f"{host_header}:{port}"
    pinned = urlunsplit((parsed.scheme, f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}",
                         parsed.path or "/", parsed.query, ""))
    headers = {"Host": host_header}
    extensions = {"sni_hostname": host} if parsed.scheme.lower() == "https" else {}
    return pinned, headers, extensions


async def fetch(url: str, settings: Settings | None = None, sig: str = "") -> tuple[bytes, str]:
    """Return (bytes, content_type) for a proxy URL Narratarr signed.

    Redirects are followed by hand, one hop at a time, so a redirect cannot smuggle the fetch onto
    an address that was not checked.
    """
    if not verified(url, sig):
        raise NotAllowed(REFUSED)
    hit = _cached(url)
    if hit:
        return hit
    allowed = allowed_targets(settings)
    try:
        async with _slots():
            async with asyncio.timeout(TOTAL_TIMEOUT):
                body, content_type = await _hops(url, allowed)
    except TimeoutError as e:
        raise Failed(FAILED) from e
    _store(url, body, content_type)
    return body, content_type


async def _hops(url: str, allowed: set[tuple[str, int]]) -> tuple[bytes, str]:
    current = url
    async with httpx.AsyncClient(
        timeout=TIMEOUT, follow_redirects=False, transport=_TRANSPORT
    ) as client:
        for _ in range(MAX_HOPS + 1):
            pinned, headers, extensions = await _pinned(current, allowed)
            try:
                async with client.stream(
                    "GET", pinned, headers=headers, extensions=extensions
                ) as response:
                    if response.is_redirect:
                        current = urljoin(current, response.headers.get("location", ""))
                        if target_of(current) is None:
                            raise NotAllowed(REFUSED)
                        continue
                    if response.status_code != 200:
                        raise Failed(FAILED)
                    content_type = (
                        (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                    )
                    if content_type not in IMAGE_TYPES:
                        raise Failed(FAILED)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_BYTES:
                            raise Failed(FAILED)
                        chunks.append(chunk)
                    return b"".join(chunks), content_type
            except httpx.HTTPError as e:
                raise Failed(FAILED) from e

    raise Failed(FAILED)
