"""HTTP API + static web UI."""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import ipaddress
import os
import platform
import re
import shutil
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from xml.etree.ElementTree import ParseError

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel

from . import (apiv1, audible, audiobookshelf, auth, brave, config, db, downloaders, ebooks, importer, media, ratings,
               routing, search, tokens, updates, users, wanted)
from .audiobookshelf import Audiobookshelf, AudiobookshelfError
from .downloaders import ClientError
from . import alldebrid, hardcover, languages, notify, tidy
from .alldebrid import AllDebrid, AllDebridError
from . import torbox
from .premiumize import Premiumize, PremiumizeError
from .torbox import TorBox, TorBoxError
from .realdebrid import RealDebrid, RealDebridError
from .sources import CATALOGS, ORDER, Prowlarr, ProwlarrError, Torznab, TorznabError, all_sources, ebook_indexers, get_source, source_for_url
from .worker import Worker, has_files, readable_error, safe_name, tmp_dir, unstage

log = logging.getLogger("narratarr.api")


STATIC = Path(__file__).parent / "static"
# A book Audnex serves from `uk` (Project Hail Mary). Its rating anchors the region Test button.
PROBE_ASIN = "B08GB2RLKM"
COVER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    auth.adopt_env_password()
    auth.announce_setup()
    worker = Worker()
    app.state.worker = worker
    app.state.tasks = set()
    worker.start()
    if config.load().ratings_enabled:
        ratings.start_filler()  # nothing is ever queued with the feature off
    yield
    await worker.stop()


# A release's indexer link and tracker list stay on the server. Either can carry a private tracker's
# passkey (a Torznab feed straight from a tracker, a magnet's announce URLs), the page never uses them,
# and listeners see library and Discover rows too. The worker reads them from the database.
SERVER_ONLY = frozenset({"download_url", "trackers"})


def _scrub(value):
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k not in SERVER_ONLY}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


class ScrubbedJSON(JSONResponse):
    def render(self, content) -> bytes:
        return super().render(_scrub(content))


# The internal API is the web UI's and changes freely, so it isn't published; apps use /api/v1.
app = FastAPI(title="Narratarr", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
              default_response_class=ScrubbedJSON)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/api/v1", apiv1.v1)


@app.middleware("http")
async def revalidate_static(request, call_next):
    # Make browsers re-check UI files so updates show up without a hard refresh.
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# GETs that cost something (an indexer or Brave query) get the same protection as writes.
COSTLY_GETS = ("/api/discover", "/api/suggest", "/api/authors/search")


def host_allowed(host: str) -> bool:
    """Only answer to names that can't be hijacked through DNS rebinding.

    A malicious website can point its own domain at 127.0.0.1 and then talk to this app
    as if it were same-origin. IP addresses, plain machine names and local-only domains
    can't be used that way; anything else must be listed in NARRATARR_HOSTS.
    """
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host  # drop a :port, keep IPv6
    name = name.strip("[]").lower()
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if "." not in name or name.endswith((".local", ".lan", ".home", ".internal", ".home.arpa", ".ts.net")):
        return True
    extra = {h.strip().lower() for h in os.environ.get("NARRATARR_HOSTS", "").split(",") if h.strip()}
    return name in extra or any(name.endswith("." + h.lstrip("*.")) for h in extra if h.startswith("*."))


def cross_site(request) -> bool:
    """Whether a browser is making this request on behalf of another website."""
    site = request.headers.get("sec-fetch-site", "")
    if site:  # modern browsers say outright
        return site in ("cross-site", "same-site")
    origin = request.headers.get("origin", "")
    if not origin:
        return False  # curl, scripts, old browsers' GETs
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlparse(origin).netloc.lower() != host.split(",")[0].strip().lower()


@app.middleware("http")
async def same_site_only(request, call_next):
    """Refuse requests that a *website* in the user's browser sends here, and unknown hostnames.

    Nothing on another site should be able to start downloads, delete books, move folders,
    or spend the user's indexer and Brave quotas on this machine.
    """
    if request.url.path != "/api/health" and not host_allowed(request.headers.get("host", "")):
        return Response(
            "Narratarr doesn't answer to this hostname. Open it by IP address or machine name, "
            "or add the name to NARRATARR_HOSTS.", status_code=421,
        )
    guarded = request.method in ("POST", "PUT", "PATCH", "DELETE") or request.url.path.startswith(COSTLY_GETS)
    if guarded and cross_site(request):
        return Response("Requests from other websites aren't allowed.", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def require_sign_in(request, call_next):
    """Every API call needs a signed-in user (see auth.py for the exceptions); some need an admin."""
    path = request.url.path
    if not path.startswith("/api/") or path in auth.OPEN or path == "/api/v1" or path.startswith("/api/v1/"):
        return await call_next(request)
    user = auth.current_user(request)
    if user is None:
        setup = users.count() == 0
        return JSONResponse({"detail": "Create the admin account first." if setup else "Sign in first.",
                             "setup": setup}, status_code=401)
    if user["role"] != "admin" and auth.admin_only(request.method, path):
        return JSONResponse({"detail": "Only an admin can do that."}, status_code=403)
    request.state.user = user
    token = db.viewer.set(user["id"])
    try:
        return await call_next(request)
    finally:
        db.viewer.reset(token)


def _worker() -> Worker:
    return app.state.worker


def _source_error(e: Exception, label: str = "AudiobookBay") -> HTTPException:
    if isinstance(e, httpx.HTTPStatusError):
        return HTTPException(502, f"{label} returned an error ({e.response.status_code}). It may be down or moved.")
    return HTTPException(
        502, f"Couldn't reach {label}. The site may be down. Try again in a few minutes, or try another source."
    )


def _resolve(url: str, name: str | None = None):
    """The source a book link belongs to (the named one, if given)."""
    try:
        source = get_source(name) if name else source_for_url(url)
    except ValueError:
        raise HTTPException(400, "Unknown source.")
    if source is None or not source.owns(url):
        raise HTTPException(400, "That link isn't from a supported source.")
    return source


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health", include_in_schema=False)
async def health():
    return {"ok": True}


# ---- discover -------------------------------------------------------------


@app.get("/api/sources")
async def sources():
    found = all_sources()
    settings = config.load().public()
    # Indexer sources appear once they have an address and a key. The catalogs need one of them,
    # since their books are found on your indexers.
    visible = set(ORDER) - {"prowlarr", "torznab", *CATALOGS}
    if settings["prowlarr_configured"]:
        visible.add("prowlarr")
    if settings["torznab_configured"]:
        visible.add("torznab")
    if settings["indexer_configured"]:
        visible |= set(CATALOGS)
    return [
        {
            "name": name,
            "label": found[name].label,
            "description": found[name].description,
            "delivery": found[name].delivery,
            "default_label": found[name].default_label,
            "categories": [{"slug": c.slug, "name": c.name} for c in found[name].categories()],
        }
        for name in ORDER
        if name in visible
    ]


@app.get("/api/discover")
async def discover(q: str = "", category: str = "", page: int = 1, source: str = "librivox",
                   kind: Literal["audiobook", "ebook"] = "audiobook", sort: str = "", region: str = ""):
    try:
        src = get_source(source)
    except ValueError:
        raise HTTPException(400, "Unknown source.")
    if src.name == "prowlarr" and kind == "ebook":
        src = ebook_indexers()  # the same indexers, searched in their ebook categories
    # The Audible catalog can be searched in another store an admin turned on, for this search only.
    stores = audible.regions() if src.name == "audible" else []
    region = region.strip().lower()
    if region and src.name == "audible" and region not in stores:
        raise HTTPException(400, "That Audible store isn't one you can search here. "
                                 "An admin can add it under Settings → Search & sources.")
    if src.name == "audible":
        with audible.using(region):
            data = await _discover_fetch(src, q, category, page, kind)
        data["region"] = region or stores[0]
        if q.strip() and not region and not data["items"]:
            # Nothing in the main store: try the others, in the order the admin listed them.
            for other in stores[1:]:
                with audible.using(other):
                    found = await _discover_fetch(src, q, category, page, kind)
                if found["items"]:
                    data = {**found, "region": other, "region_note":
                            f"Nothing in the {audible.NAMES[stores[0]]} store, so these are from {audible.NAMES[other]}."}
                    break
    else:
        data = await _discover_fetch(src, q, category, page, kind)
    return await _discover_finish(data, src, kind, sort)


async def _discover_fetch(src, q: str, category: str, page: int, kind: str) -> dict:
    settings = config.load()
    use_brave = src.name == "audiobookbay" and settings.search_provider == "brave" and settings.brave_api_key
    try:
        if q.strip() and use_brave:
            data = await search.brave_smart_search(
                q.strip(), settings.brave_api_key, settings.abb_base_url, page, settings.smart_search
            )
        elif q.strip() and src.name == "prowlarr":
            data = await search.careful_search(src, q.strip(), settings.smart_search)
        elif q.strip() and src.name in CATALOGS:
            data = {**(await src.search(q.strip(), page)).to_dict(), "did_you_mean": ""}
        elif q.strip():
            data = await search.smart_search(src, q.strip(), page, use_suggestions=settings.smart_search)
        elif src.name == "audiobookbay":
            data = await search.latest_batch(src, page, category or None)  # the site shows only 9 per page
        else:
            data = (await src.latest(page, category or None)).to_dict()
    except (ProwlarrError, audible.AudibleError) as e:
        raise HTTPException(502, str(e))
    except httpx.HTTPError as e:
        raise _source_error(e, src.label)
    except brave.BraveError as e:
        raise HTTPException(502, str(e))
    return data


async def _discover_finish(data: dict, src, kind: str, sort: str) -> dict:
    books = db.list_books()
    owned = {b["release_url"]: b for b in books if b["release_url"]} | {b["source_url"]: b for b in books}
    want = languages.parse(config.load().languages)
    # Which client would take each result, resolved once per request. The chip is a hint, not a
    # promise: the grab re-resolves, because a rule can change between showing a row and clicking it.
    settings = config.load()
    client_by_id = {e.id: e for e in downloaders.entries(settings)}
    shelf = wanted.owned_index(await audiobookshelf.owned(settings)) if src.name in CATALOGS else (set(), {})
    for item in data["items"]:
        b, e = owned.get(item["url"]), owned.get(wanted.url_for(item["url"], "ebook"))
        item["abs"] = bool(shelf[0] or shelf[1]) and not (b or e) and wanted.in_owned(item, shelf)
        item["source"] = src.name
        # Indexers rarely say what language a release is in; its name often does ("[German]", "Hörbuch").
        item["language"] = languages.name(item.get("language")) or (
            languages.detect(item.get("title") or "") if src.name in ("prowlarr", "torznab", "audiobookbay") else "")
        item["lang_ok"] = languages.allowed(item["language"], want)
        item["library"] = {"id": (b or e)["id"], "status": (b or e)["status"]} if b or e else None
        item["client"] = None
        if src.delivery != "direct":  # a direct source needs no client, so the row has no chip
            # A source that does not report an indexer per row (AudiobookBay) is routed by its own
            # name, which is what the indexer picker offers and what coverage() reports on.
            decision = routing.resolve(settings, item.get("indexer") or src.label, kind,
                                       item.get("protocol") or ("usenet" if item.get("nzb_url") else "torrent"))
            entry = client_by_id.get(decision.client_id)
            if decision.client_id:
                item["client"] = {"id": decision.client_id, "label": entry.label if entry else "",
                                  "rule": decision.rule}
    # Ratings: read from the cache only. Anything missing is filled in the background and shows
    # up on the next search, so a slow ratings provider never holds up a page.
    _provider = ratings.provider()
    if _provider is not None:
        ratings.ensure_filler()  # switched on since startup: the filler wasn't started then
    for item in data["items"]:
        ratings.enrich(item, provider_obj=_provider)
    if sort == "rating":
        data["items"] = ratings.sort_items(data["items"])
    if src.name == "prowlarr" and kind == "ebook" and not data["items"]:
        data["note"] = await _no_ebook_indexers(src)
    return data


async def _no_ebook_indexers(src: Prowlarr) -> str:
    """Why an ebook search came back empty, when the reason is that no indexer has ebooks at all."""
    names = await src.offering()
    if names == []:
        return (f"None of your Prowlarr indexers offer ebooks (category {', '.join(src.cats)}). "
                "Add one that does in Prowlarr, or change the ebook categories in Settings.")
    return ""


@app.get("/api/suggest")
async def suggest(q: str):
    if len(q.strip()) < 3 or not config.load().smart_search:
        return []
    return search.relevant(q, await search.suggestions(q.strip(), limit=8))[:6]


@app.get("/api/details")
async def details(url: str, source: str | None = None):
    src = _resolve(url, source)
    try:
        d = await src.details(url)
    except (ProwlarrError, TorznabError) as e:
        raise HTTPException(410, str(e))
    except audible.AudibleError as e:
        raise HTTPException(502, str(e))
    except httpx.HTTPError as e:
        raise _source_error(e, src.label)
    data = d.to_dict()
    data["source"] = src.name
    b = db.get_by_url(url) or db.get_by_url(wanted.url_for(url, "ebook"))
    data["library"] = {"id": b["id"], "status": b["status"]} if b else None
    return data


# ---- library --------------------------------------------------------------


class AddBook(BaseModel):
    url: str
    download: bool = True
    source: str | None = None
    format: Literal["audiobook", "ebook", "both"] = "audiobook"  # catalog books; or "ebook" for an ebook release


@app.get("/api/library")
async def library():
    books = db.list_books()
    pairs = wanted.companions(books)
    names = {u["id"]: u["username"] for u in users.all_users()}
    for b in books:
        b["companion_id"] = pairs[b["id"]]["id"] if b["id"] in pairs else None  # the same book in its other format
        b["requested_by_name"] = names.get(b.get("requested_by"), "")
    return books


_scan_lock = threading.Lock()
MISSING_SCAN_SECONDS = 60  # how long a check waits on the library folder before it's called dead
MASS_MISSING_MIN = 5  # this many missing at once asks the admin to confirm first: it may be a drive that isn't mounted


def _check_library_root() -> None:
    """Refuse a check when the library itself looks offline, so a dead mount can't end in every
    book being called missing."""
    root = Path(config.load().library_dir).expanduser()
    if not root.is_dir() or not any(root.iterdir()):
        raise HTTPException(409, f"Narratarr can't see your library folder ({root}): it's missing or "
                                 "empty. If it's on a network drive, make sure it's mounted, then check again.")


def _find_missing() -> dict:
    """The scan itself, run off the event loop so a stuck network drive can't hang the server.
    The thread takes the scan lock and holds it to the end, so even after the request gives up,
    a hung drive can't let more checks pile up behind it."""
    if not _scan_lock.acquire(blocking=False):
        raise HTTPException(409, "A check is already running. Narratarr is still waiting for the "
                                 "library folder to answer.")
    try:
        _check_library_root()
        candidates = [b for b in db.list_books() if b.get("path") and b["status"] == "completed"]
        missing = [b for b in candidates if _media_missing(b)]
        return {"books": missing, "checked": len(candidates), "suspect": len(missing) >= MASS_MISSING_MIN}
    finally:
        _scan_lock.release()


async def _confirmed_gone(book: dict) -> bool:
    """Check the library is reachable, then that this book's files really are gone — off the
    event loop, so a dead mount refuses the mark instead of hanging the server."""
    def check() -> bool:
        _check_library_root()
        return _media_missing(book)
    try:
        return await asyncio.wait_for(asyncio.to_thread(check), MISSING_SCAN_SECONDS)
    except TimeoutError:
        raise HTTPException(504, "Your library folder didn't answer in time. If it's on a network "
                                 "drive, check the connection, then try again.")


@app.get("/api/library/missing")
async def library_missing(request: Request):
    """Books whose files are gone from disk — moved or deleted behind Narratarr's back."""
    if request.state.user["role"] != "admin":
        raise HTTPException(403, "Only admins can check the library for missing books.")
    try:
        return await asyncio.wait_for(asyncio.to_thread(_find_missing), MISSING_SCAN_SECONDS)
    except TimeoutError:
        raise HTTPException(504, "Your library folder didn't answer in time. If it's on a network "
                                 "drive, check the connection, then try again.")


def _media_missing(book: dict) -> bool:
    """A book's media is gone when the path it remembers no longer holds any audio or
    ebook files — the whole folder, or every file in it, was moved or deleted."""
    p = Path(book["path"]) if book.get("path") else None
    if not p:
        return False
    if not p.exists():
        return True
    exts = set(media.AUDIO_TYPES) | set(ebooks.EBOOK_TYPES)
    files = [p] if p.is_file() else (f for f in p.rglob("*") if f.is_file())
    return not any(f.suffix.lower() in exts and not f.name.startswith("._") for f in files)


@app.get("/api/library/ratings")
async def library_ratings():
    """The rating pill for each library book that has one, from the cache only (PR #14, curator8888).

    Its own request rather than part of /api/library, which the page asks for every two seconds: the
    Library asks for this once per visit. Only books with an ASIN are queued for the background
    filler, so a large library of imported books never turns into a search per book."""
    p = ratings.provider()
    if p is None:
        return {"off": True, "ratings": {}}
    ratings.ensure_filler()

    def collect() -> dict:
        out = {}
        for b in db.list_books():
            item = ratings.enrich({"title": b["title"], "author": b["author"], "asin": b.get("asin") or "",
                                   "source": b["source"]}, provider_obj=p, fill=bool(b.get("asin")))
            if item["rating"]:
                out[b["id"]] = item["rating"]
        return out

    return {"off": False, "ratings": await asyncio.to_thread(collect)}


@app.get("/api/stats")
async def stats():
    return db.stats()


def _needs_approval(me: dict | None) -> bool:
    """A listener's request waits for an admin, unless the admin turned that off."""
    return bool(me) and me["role"] != "admin" and config.load().listener_approval


def _hold_for_approval(book: dict, me: dict) -> dict:
    """Park a book until an admin approves it, and let the admins know."""
    if book["status"] != "requested":
        db.update(book["id"], status="requested", error="", requested_by=book.get("requested_by") or me["id"])
        book = db.get(book["id"])
        notify.emit("wanted", book, me["username"])
    return book


@app.post("/api/library")
async def add_book(body: AddBook, request: Request):
    source = _resolve(body.url, body.source)
    me = getattr(request.state, "user", None)
    hold = _needs_approval(me)
    if source.name in CATALOGS:
        kinds = ("audiobook", "ebook") if body.format == "both" else (body.format,)
        return await _add_wanted(body.url, body.download, me["id"] if me else None, source.name, kinds, hold)
    existing = db.get_by_url(body.url)
    if existing:
        if body.download and existing["status"] in ("wanted", "failed", "requested"):
            if hold:
                return _hold_for_approval(existing, me)
            db.update(existing["id"], status="queued", error="")
            _worker().poke()
        return db.get(existing["id"])
    try:
        d = await source.details(body.url)
    except ProwlarrError as e:
        raise HTTPException(410, str(e))
    except httpx.HTTPError as e:
        raise _source_error(e, source.label)
    # A release found in the ebook categories, or one whose files are an ebook format, is an ebook.
    ebook = source.name == "prowlarr" and (body.format == "ebook" or wanted.release_kind(d.to_dict()) == "ebook")
    book = db.insert(
        {
            "kind": "ebook" if ebook else "audiobook",
            "source": source.name,
            "source_url": d.url,
            "title": d.title,
            "author": d.author,
            "narrators": d.narrators,
            "cover_url": d.cover_url,
            "description": d.description,
            "language": d.language,
            "categories": d.categories,
            "format": d.format,
            "bitrate": d.bitrate,
            "length": d.length,
            "size": d.size,
            "info_hash": d.info_hash,
            "trackers": d.trackers,
            "files": d.files,
            "protocol": d.protocol,
            "indexer": d.indexer,
            "release": d.release,
            "download_url": d.download_url,
            "status": "requested" if hold else "queued" if body.download else "wanted",
            "requested_by": me["id"] if me else None,
        }
    )
    if book["status"] == "queued":
        _worker().poke()
    if me and (not body.download or me["role"] != "admin"):  # a listener's pick is announced as a request too
        notify.emit("wanted", book, me["username"])
    return book


async def _catalog_book(url: str, source: str) -> dict:
    """A catalog book's details, in the shape wanted.add_wanted takes."""
    if source == "audible":
        try:
            b = await audible.book(audible.asin_from_url(url), r=audible.region_from_url(url) or None)
        except audible.AudibleError as e:
            raise HTTPException(502, str(e))
        if not b:
            raise HTTPException(404, "Audible doesn't have that book any more.")
        return b
    src = get_source(source)
    try:
        d = await src.details(url.split("#")[0])
    except httpx.HTTPError as e:
        raise _source_error(e, src.label)
    return {**d.to_dict(), "url": d.url}


async def _add_wanted(url: str, search_now: bool, user_id: int | None = None, source: str = "audible",
                      kinds: tuple[str, ...] = ("audiobook",), hold: bool = False) -> dict:
    """A catalog book goes to Wanted, in each format asked for; Narratarr then looks for releases.
    Held for approval (status "requested"), nothing is looked for until an admin says yes.

    Returns the first format's library row (the audiobook, when both were asked for)."""
    b = await _catalog_book(url, source)
    rows = []
    for kind in kinds:
        added = wanted.add_wanted(b, kind, source, "requested" if hold else "wanted")
        if added and user_id:
            db.update(added["id"], requested_by=user_id)
            added = db.get(added["id"])
            notify.emit("wanted", added)
        book = (added or wanted.in_library(b.get("asin") or "", b["title"], b["author"], kind=kind)
                or db.get_by_url(wanted.url_for(b["url"], kind)))
        if search_now and book["status"] == "wanted" and book["source"] in CATALOGS:
            _background(_search_in_background(book["id"]))
        rows.append(book)
    return rows[0]


def _background(coro) -> None:
    """Run a coroutine in the background, keeping a reference so it can't be garbage-collected mid-way."""
    task = asyncio.create_task(coro)
    app.state.tasks.add(task)
    task.add_done_callback(app.state.tasks.discard)


async def _search_in_background(book_id: int) -> None:
    try:
        if await wanted.search_and_grab(db.get(book_id), hold=config.load().found_needs_approval):
            _worker().poke()
    except Exception as e:
        db.update(book_id, search_note=readable_error(e))


def _get_or_404(book_id: int) -> dict:
    book = db.get(book_id)
    if not book:
        raise HTTPException(404, "Book not found")
    return book


@app.post("/api/library/{book_id}/download")
async def download(book_id: int, request: Request):
    book = _get_or_404(book_id)
    if book["status"] in db.ACTIVE or book["status"] == "completed":
        return book
    me = getattr(request.state, "user", None)
    if _needs_approval(me):
        return _hold_for_approval(book, me)
    if book["source"] in CATALOGS:  # no release picked yet: look for one now
        try:
            pick = await wanted.search_and_grab(book)
        except ProwlarrError as e:
            raise HTTPException(502, str(e))
        if not pick:
            raise HTTPException(404, f"{db.get(book_id)['search_note']} Narratarr will keep looking.")
        _worker().poke()
        return db.get(book_id)
    changes = {"client_job_id": ""} if book["status"] == "failed" else {}  # a failed client job starts over
    db.update(book_id, status="queued", error="", progress=0, detail="", **changes)
    _worker().poke()
    return db.get(book_id)


async def _drop_from_client(book: dict) -> None:
    """Stopping a download in Narratarr stops it in SABnzbd, NZBGet, qBittorrent, Transmission or Deluge too."""
    if not book["client_job_id"] or book["status"] not in db.ACTIVE:
        return
    entry = downloaders.entry_for_job(config.load(), book["download_client"])
    try:
        if entry and entry.delivery == "usenet":
            async with downloaders.client_for(entry) as client:
                await client.delete(book["client_job_id"])
        elif entry and entry.type in ("qbittorrent", "transmission", "deluge"):
            async with downloaders.client_for(entry) as client:
                await client.delete(book["client_job_id"], files=True, tag=f"narratarr-{book['id']}")
    except ClientError:
        pass
    db.update(book["id"], client_job_id="")


@app.post("/api/library/{book_id}/stop")
async def stop(book_id: int):
    book = _get_or_404(book_id)
    await _worker().cancel_and_wait(book_id)
    await _drop_from_client(book)
    db.update(book_id, status="wanted", speed=0, progress=0, detail="")
    return db.get(book_id)


@app.post("/api/library/{book_id}/mark-missing")
async def mark_missing(book_id: int, request: Request):
    """Flag a book whose files are gone. The entry stays as a reminder of what the library
    had, until the book is wanted again or removed — and it no longer counts as owned."""
    if request.state.user["role"] != "admin":
        raise HTTPException(403, "Only admins can mark books missing.")
    book = _get_or_404(book_id)
    if book["status"] != "completed" or not await _confirmed_gone(book):
        raise HTTPException(409, "Only a book in your library whose files are gone can be marked missing.")
    db.update(book_id, status="missing", speed=0, detail="", error="")
    return db.get(book_id)


@app.post("/api/library/{book_id}/mark-wanted")
async def mark_wanted(book_id: int, request: Request):
    """Put a book back on the Wanted list — for a book that went missing, so automatic
    search (or a manual pick) finds a release for it again."""
    if request.state.user["role"] != "admin":
        raise HTTPException(403, "Only admins can mark books wanted.")
    book = _get_or_404(book_id)
    # Status first: a book that's still downloading is refused without its folder being touched,
    # and its client_job_id stays put.
    if book["status"] not in ("completed", "missing") or not await _confirmed_gone(book):
        raise HTTPException(409, "Only a book whose files are gone can go back to Wanted.")
    # Home it at a catalog so the automatic search picks it up — due_for_search only looks at
    # catalog books, on purpose (a stopped Prowlarr or ABB download must not search itself again).
    source, url = wanted.catalog_for(book)
    url = wanted.url_for(url, wanted.kind_of(book))
    if url != book["source_url"] and db.get_by_url(url):
        raise HTTPException(409, f"{book['title']} is already in your library as another entry.")
    db.update(
        book_id, source=source, source_url=url, status="wanted", release_url="", protocol="",
        download_url="", info_hash="", trackers=[], files=[], indexer="", release="",
        found_by_search=0, error="", detail="", search_note="", path="", progress=0, speed=0,
        client_job_id="", completed_at=None, import_mode="", last_searched=0,
    )
    return db.get(book_id)


class BookEdit(BaseModel):
    title: str | None = None
    author: str | None = None
    narrators: list[str] | None = None
    series: str | None = None  # empty: not in a series
    series_number: str | None = None
    year: str | None = None


def _tidy(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


@app.patch("/api/library/{book_id}")
async def edit_book(book_id: int, body: BookEdit):
    """Correct what Narratarr shows for a book. Its files and folder stay as they are."""
    book = _get_or_404(book_id)
    changes: dict = {}
    if body.title is not None:
        changes["title"] = _tidy(body.title, 300)
        if not changes["title"]:
            raise HTTPException(400, "A book needs a title.")
    if body.author is not None:
        changes["author"] = _tidy(body.author, 300)
    if body.narrators is not None:
        changes["narrators"] = [n for n in (_tidy(x, 120) for x in body.narrators[:8]) if n]
    if body.series is not None or body.series_number is not None:
        old = (book.get("series") or [{}])[0] if book.get("series") else {}
        name = _tidy(body.series if body.series is not None else old.get("title", ""), 200)
        number = _tidy(body.series_number if body.series_number is not None else old.get("sequence", ""), 12)
        if number and not re.fullmatch(r"\d+(\.\d+)?", number):
            raise HTTPException(400, "The book's number in its series should be a number, like 3 or 2.5.")
        # The series keeps Audible's ID while its name is unchanged, so following it still works.
        changes["series"] = [{"asin": old.get("asin", "") if name == old.get("title") else "", "title": name,
                              "sequence": number}] if name else []
    if body.year is not None:
        year = body.year.strip()
        if year and not re.fullmatch(r"\d{4}", year):
            raise HTTPException(400, "The year should be four digits, like 1965.")
        released = book.get("released") or ""
        changes["released"] = (released if released[:4] == year else year) if year else ""
    if changes:
        db.update(book_id, **changes)
    return db.get(book_id)


@app.get("/api/library/{book_id}/audible-match")
async def audible_match(book_id: int):
    """What Audible has for this book, to fill the Edit details form with. Saves nothing."""
    book = _get_or_404(book_id)
    try:
        b = await wanted.audible_match(book)
    except audible.AudibleError as e:
        raise HTTPException(502, str(e))
    if not b:
        raise HTTPException(404, "Audible doesn't have a book with exactly this title and author. "
                                 "Check them, or fill in the details yourself.")
    series = (b.get("series") or [{}])[0] if b.get("series") else {}
    return {"asin": b["asin"], "title": b["title"], "author": b["author"], "narrators": b["narrators"],
            "series": audible.series_name(series.get("title", "")), "series_number": series.get("sequence", ""),
            "year": (b.get("released") or "")[:4], "series_first": b.get("series_first", "")}


@app.delete("/api/library/{book_id}")
async def remove_book(book_id: int, request: Request, delete_files: bool = False):
    """Admins remove anything. A listener can take back their own request, as long as it isn't in the library yet."""
    book = _get_or_404(book_id)
    me = request.state.user
    if me["role"] != "admin":
        if book.get("requested_by") != me["id"] or book["status"] in ("completed", "missing"):
            raise HTTPException(403, "You can remove the books you asked for, until they're in the library.")
        delete_files = False
    return await remove(book_id, delete_files)


async def remove(book_id: int, delete_files: bool = False):
    book = _get_or_404(book_id)
    await _worker().cancel_and_wait(book_id)
    await _drop_from_client(book)
    await asyncio.to_thread(unstage, db.get(book_id) or book)  # stopped mid-filing: back into view first
    settings = config.load()
    if delete_files and book["path"]:
        await asyncio.to_thread(_delete_files, book, settings)
    kept = await asyncio.to_thread(_clear_tmp, book, settings)
    db.delete(book_id)
    return {"ok": True, "kept": kept}


def _delete_files(book: dict, settings: config.Settings) -> None:
    """Delete a book's files. Only ever inside the library, and never another book's files.

    An audiobook's folder can also hold the same book's ebook: then everything but the
    ebook (and the cover and description it shows with) goes. An ebook is just its file,
    plus its folder when nothing else is left in it.
    """
    root = Path(settings.library_dir).expanduser().resolve()
    path = Path(book["path"]).resolve()
    if root not in path.parents or not path.exists():
        return
    others = [Path(b["path"]).resolve() for b in db.list_books() if b["path"] and b["id"] != book["id"]]
    if path.is_file():
        if path in others:
            return
        path.unlink()
        folder = path.parent
        alone = not any(o == folder or folder in o.parents or o in folder.parents for o in others)
        if folder != root and alone and all(ebooks.sidecar(p) or ebooks.clutter(p) for p in folder.iterdir()):
            shutil.rmtree(folder, ignore_errors=True)
        return
    inside = [o for o in others if o == path or path in o.parents]
    if not inside:
        shutil.rmtree(path, ignore_errors=True)
    elif path not in inside and all(o.parent == path and not o.is_dir() for o in inside):
        # Its other format's file lives here too. The two only ever share a folder the audiobook made, or one
        # that held nothing but the ebook (see worker._companion_folder), so the rest is the audiobook's:
        # everything goes except the ebook and the cover and description it shows with.
        for item in path.iterdir():
            if item in inside or item.name.lower().startswith("cover.") or item.name == "desc.txt":
                continue
            shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)


def _clear_tmp(book: dict, settings: config.Settings) -> str:
    """Drop a removed book's temp folder, unless it holds files that exist nowhere else.

    A move-style import or a Usenet download that was stopped part-way has the user's only
    copy sitting in there. Those go back where they came from, or to a "recovered" folder.
    """
    tmp = tmp_dir(book, settings)
    job = downloaders.entry_for_job(settings, book["download_client"])
    usenet = book["download_client"] in downloaders.USENET_CLIENTS or (job is not None and job.delivery == "usenet")
    came_from_elsewhere = book["import_mode"] == "move" or usenet
    if not (has_files(tmp) and came_from_elsewhere):
        shutil.rmtree(tmp, ignore_errors=True)
        return ""
    target = None
    if book["import_mode"] == "move":
        original = importer.path_of(book["source_url"].split("#")[0])
        if not original.exists():
            files = [p for p in tmp.rglob("*") if p.is_file()]
            if original.suffix and len(files) == 1:  # it was a single loose file
                original.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(files[0]), str(original))
                shutil.rmtree(tmp, ignore_errors=True)
                return str(original)
            target = original
    if target is None:
        target = tmp.parent / f"recovered-{book['id']}-{int(time.time())}"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(tmp), str(target))
    return str(target)


# ---- player ---------------------------------------------------------------


def _book_dir(book_id: int) -> Path:
    book = _get_or_404(book_id)
    path = Path(book["path"]) if book["path"] else None
    if book["status"] != "completed" or not path or not path.is_dir():
        raise HTTPException(404, "This book hasn't been downloaded yet.")
    return path


@app.get("/api/library/{book_id}/media")
async def book_media(book_id: int):
    info = await asyncio.to_thread(media.describe, _book_dir(book_id))
    if not info["files"]:
        raise HTTPException(404, "No playable audio files were found in this book's folder.")
    return info


@app.get("/api/library/{book_id}/stream/{index}")
async def stream(book_id: int, index: int):
    book_dir = _book_dir(book_id)
    files = await asyncio.to_thread(media.audio_files, book_dir)
    if not 0 <= index < len(files):
        raise HTTPException(404, "No such file")
    path = files[index]
    # FileResponse handles Range requests, so the player can seek instantly.
    return FileResponse(path, media_type=media.AUDIO_TYPES[path.suffix.lower()])


@app.get("/api/library/{book_id}/cover")
async def cover(book_id: int):
    book = _get_or_404(book_id)
    path = Path(book["path"]) if book["path"] else None
    # Only plain images, never SVG or anything else that could run script on Narratarr's own address.
    safe = {"headers": {"X-Content-Type-Options": "nosniff"}}
    cached = {"headers": {"X-Content-Type-Options": "nosniff", "Cache-Control": "max-age=86400"}}
    folder = path.parent if path and path.is_file() and wanted.kind_of(book) == "ebook" else path
    if folder and folder.is_dir():
        for found in sorted(folder.glob("cover.*")):
            if found.suffix.lower() in COVER_TYPES:
                return FileResponse(found, media_type=COVER_TYPES[found.suffix.lower()], **safe)
        if folder == path:
            art = await asyncio.to_thread(importer.embedded_cover, path)
        else:
            art = await asyncio.to_thread(ebooks.epub_cover, path) if path.suffix.lower() == ".epub" else None
        if art and art[1] in COVER_TYPES.values():
            return Response(art[0], media_type=art[1], **cached)
    if book["cover_url"].startswith(("http://", "https://")):
        return RedirectResponse(book["cover_url"])
    raise HTTPException(404, "No cover")


def _ebook_path(book_id: int) -> tuple[dict, Path]:
    book = _get_or_404(book_id)
    path = Path(book["path"]) if book["path"] else None
    if wanted.kind_of(book) != "ebook" or book["status"] != "completed" or not path or not ebooks.is_ebook(path):
        raise HTTPException(404, "This ebook hasn't been downloaded yet.")
    return book, path


@app.get("/api/library/{book_id}/ebook")
async def ebook_file(book_id: int, inline: bool = False):
    """The ebook itself, to save or open in a reading app. A download, except a PDF the reader shows."""
    book, path = _ebook_path(book_id)
    name = f"{safe_name(book['title'], 'Ebook')}{path.suffix.lower()}"
    shown = inline and path.suffix.lower() == ".pdf"  # the browser's own PDF viewer; never anything that runs script
    return FileResponse(path, media_type=ebooks.EBOOK_TYPES[path.suffix.lower()], filename=name,
                        content_disposition_type="inline" if shown else "attachment",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"})


# Pages of a book come from the internet, so they're locked down: no scripts, nothing from outside
# Narratarr, no forms, and only the reader may frame them. They keep Narratarr's origin (without
# scripts) so the reader can lay them out as pages.
READER_CSP = ("default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
              "media-src 'self'; script-src 'none'; sandbox allow-same-origin; frame-ancestors 'self'; "
              "base-uri 'none'; form-action 'none'")


@app.get("/api/library/{book_id}/read")
async def read_book(book_id: int):
    """What the reader needs: the reading order and the table of contents."""
    _, path = _ebook_path(book_id)
    if path.suffix.lower() != ".epub":
        raise HTTPException(415, "Narratarr can show EPUB books. Download this one to read it in another app.")
    try:
        index = await asyncio.to_thread(ebooks.epub_index, path)
    except (ValueError, KeyError, zipfile.BadZipFile, ParseError, OSError) as e:
        raise HTTPException(422, f"This EPUB can't be opened. It may be damaged. ({type(e).__name__})")
    return {k: index[k] for k in ("title", "spine", "toc", "rtl")}


@app.get("/api/library/{book_id}/read/{member:path}")
async def read_page(book_id: int, member: str):
    """One file from inside the book: a chapter, or a picture, stylesheet or font it uses."""
    _, path = _ebook_path(book_id)
    if path.suffix.lower() != ".epub":
        raise HTTPException(404, "Not an EPUB.")
    try:
        found = await asyncio.to_thread(ebooks.epub_member, path, member)
    except (ValueError, KeyError, zipfile.BadZipFile, ParseError, OSError):
        found = None
    if not found:
        raise HTTPException(404, "That isn't in this book.")
    data, kind = found
    headers = {"Content-Security-Policy": READER_CSP, "X-Content-Type-Options": "nosniff",
               "Cache-Control": "private, max-age=3600", "Referrer-Policy": "no-referrer"}
    if kind == "application/octet-stream":
        headers["Content-Disposition"] = "attachment"
    return Response(data, media_type=kind, headers=headers)


@app.post("/api/library/{book_id}/other-format")
async def other_format(book_id: int, request: Request):
    """Want the same book in the other format: the ebook of an audiobook, or the audiobook of an ebook."""
    book = _get_or_404(book_id)
    me = getattr(request.state, "user", None)
    hold = _needs_approval(me)
    other, new = wanted.want_other_format(book, "requested" if hold else "wanted")
    if not new:
        return other
    if me:
        db.update(other["id"], requested_by=me["id"])
        notify.emit("wanted", db.get(other["id"]), me["username"])
    if not hold:
        _background(_search_in_background(other["id"]))
    return db.get(other["id"])


class Progress(BaseModel):
    position: float
    duration: float = 0
    finished: bool | None = None


@app.put("/api/library/{book_id}/progress")
async def save_progress(book_id: int, body: Progress, request: Request):
    _get_or_404(book_id)
    db.save_progress(request.state.user["id"], book_id, max(0.0, body.position), body.duration or None, body.finished)
    return {"ok": True}


# ---- wanted: releases ---------------------------------------------------------


@app.get("/api/library/{book_id}/releases")
async def releases(book_id: int):
    book = _get_or_404(book_id)
    try:
        found = await wanted.find_releases(book)
    except ProwlarrError as e:
        raise HTTPException(502, str(e))
    db.update(book_id, last_searched=time.time())
    turned_down = set(book.get("skipped_releases") or [])
    for item in found:  # so nobody picks a release that already failed for this book without knowing
        item["failed"] = wanted.failed_release(book, item) or ""
        item["turned_down"] = item["url"] in turned_down
    return {"items": found[:60], "auto_match": wanted.AUTO_MATCH}


class Grab(BaseModel):
    url: str
    source: str


@app.post("/api/library/{book_id}/grab")
async def grab(book_id: int, body: Grab, request: Request):
    book = _get_or_404(book_id)
    if book["status"] in db.ACTIVE:
        raise HTTPException(409, "This book is already downloading.")
    _resolve(body.url, body.source)
    me = getattr(request.state, "user", None)
    hold = _needs_approval(me)
    was = book["status"]
    try:  # held for approval, the listener's pick is kept: approving it downloads exactly that release
        book = await wanted.grab(book_id, body.url, body.source, "requested" if hold else "queued")
    except ProwlarrError as e:
        raise HTTPException(410, str(e))
    except httpx.HTTPError as e:
        raise _source_error(e, body.source)
    if hold:
        if was != "requested":
            db.update(book_id, requested_by=book.get("requested_by") or me["id"])
            notify.emit("wanted", db.get(book_id), me["username"])
        return db.get(book_id)
    _worker().poke()
    return book


@app.post("/api/library/{book_id}/approve")
async def approve(book_id: int):
    """An admin says yes to a listener's request: download the release they picked, or start looking for one."""
    book = _get_or_404(book_id)
    if book["status"] != "requested":
        return book
    if book["source"] in CATALOGS:  # no release picked yet
        db.update(book_id, status="wanted", error="", search_note="")
        _background(_search_in_background(book_id))
    else:
        db.update(book_id, status="queued", error="", progress=0, detail="", found_by_search=0)
        _worker().poke()
    log.info("Approved %s (book %s)", book["title"], book_id)
    return db.get(book_id)


@app.post("/api/library/{book_id}/keep-looking")
async def keep_looking(book_id: int):
    """An admin turns down the release a search found: the book goes back to Wanted, and that release
    is never picked again."""
    book = _get_or_404(book_id)
    if book["status"] != "requested" or not book.get("found_by_search"):
        raise HTTPException(409, "Only a release that searching found on its own can be turned down this way.")
    try:
        book = wanted.keep_looking(book)
    except ValueError as e:
        raise HTTPException(409, str(e))
    log.info("Turned down the release found for %s (book %s); still looking", book["title"], book_id)
    return book


# ---- import ---------------------------------------------------------------------


class ScanFolder(BaseModel):
    folder: str


def _folder(path: str) -> Path:
    folder = Path(path.strip()).expanduser()
    if not path.strip() or not folder.is_dir():
        raise HTTPException(400, f"Narratarr can't find a folder at {path or 'that path'}.")
    return folder.resolve()


@app.post("/api/import/scan")
async def import_scan(body: ScanFolder):
    folder = _folder(body.folder)
    found = await asyncio.to_thread(importer.scan, folder)
    books = db.list_books()
    known_paths = {b["path"] for b in books if b["path"]} | {importer.path_of(b["source_url"]).as_posix()
                                                               for b in books if b["source"] == "local"}
    library = Path(config.load().library_dir).expanduser().resolve()
    for f in found:
        same = wanted.in_library("", f["title"], f["author"], books, f["kind"])
        f["in_library"] = f["path"] in known_paths or bool(same and f["title"] and f["author"])
        f["inside_library"] = library == Path(f["path"]) or library in Path(f["path"]).parents
    return {"folder": str(folder), "books": found}


class ImportItem(BaseModel):
    path: str
    title: str = ""
    author: str = ""


class ImportBooks(BaseModel):
    folder: str
    mode: str = "copy"  # "copy", "move" or "inplace"
    books: list[ImportItem]


@app.post("/api/import")
async def import_books(body: ImportBooks):
    folder = _folder(body.folder)
    if body.mode not in ("copy", "move", "inplace"):
        raise HTTPException(400, "Unknown import mode.")
    found = {f["path"]: f for f in await asyncio.to_thread(importer.scan, folder)}
    added = []
    for item in body.books:
        f = found.get(item.path)
        if not f:
            continue  # only books that are really in that folder
        f = {**f, "title": item.title.strip() or f["title"], "author": item.author.strip() or f["author"]}
        # The player needs an audiobook in a folder of its own; an ebook is a single file anyway.
        mode = "copy" if body.mode == "inplace" and f["single_file"] and f["kind"] == "audiobook" else body.mode
        existing = db.get_by_url(importer.url_for(Path(f["path"]))) or db.get_by_path(f["path"])
        if existing and existing["status"] == "missing":
            if mode == "inplace" and existing["path"] == f["path"]:
                # The same files are back where the entry remembered them: bring the book back.
                db.update(existing["id"], status="completed", progress=100, completed_at=time.time(),
                          detail="", error="")
                added.append(db.get(existing["id"]))
            else:
                # Files somewhere else, or a copy still to be made: the entry gets the new file's
                # facts but keeps its metadata, so a re-import can't pass a different book off as it.
                fresh = importer.as_book(f, mode, "completed" if mode == "inplace" else "queued")
                db.update(existing["id"], source="local", source_url=fresh["source_url"],
                          import_mode=fresh["import_mode"], status=fresh["status"],
                          format=fresh["format"], size=fresh["size"], path=fresh.get("path", ""),
                          progress=fresh.get("progress", 0), completed_at=fresh.get("completed_at"),
                          files=[], detail="", error="")
                added.append(db.get(existing["id"]))
            continue
        if existing:
            continue
        added.append(db.insert(importer.as_book(f, mode, "completed" if mode == "inplace" else "queued")))
    if any(b["status"] == "queued" for b in added):
        _worker().poke()
    return {"added": len(added)}


@app.post("/api/import/check-folder")
async def import_check_folder():
    """Check the watched import folder right away instead of waiting a minute."""
    return {"queued": await _worker().watch_folder()}


# ---- tidy library ---------------------------------------------------------------------------


class TidyOptions(BaseModel):
    prefer: Literal["library", "tags"] = "library"
    books: list[int] = []
    tags: bool = False
    sidecars: bool = False


def _busy() -> set[int]:
    return set(_worker().running)


@app.post("/api/tidy/preview")
async def tidy_preview(body: TidyOptions):
    """Where every finished book would go under the folder layout in Settings. Moves nothing."""
    return await asyncio.to_thread(tidy.preview, config.load(), body.prefer, _busy())


class FillDetails(BaseModel):
    batch: int = 12


@app.post("/api/tidy/fill-details")
async def tidy_fill_details(body: FillDetails):
    """Fill in the series, narrators and year that library books are missing, a few at a time: from the
    connected Audiobookshelf library first, which often has them already, then from Audible.
    Call again until `remaining` is 0. Each book is asked once; only empty details are filled."""
    settings = config.load()
    todo = [b for b in db.list_books() if wanted.details_due(b)]
    batch, filled, from_abs = todo[:max(1, min(body.batch, 25))], 0, 0
    items = []  # kept for ten minutes between batches
    if todo:
        items = await audiobookshelf.owned(settings)
        if settings.audiobookshelf_ebook_library_id:
            items = items + await audiobookshelf.owned(settings, settings.audiobookshelf_ebook_library_id)
    for b in batch:
        changed = wanted.fill_from_audiobookshelf(b, items, settings.library_dir) if items else []
        if changed:
            from_abs += 1
            b = db.get(b["id"])
            if not wanted.missing_details(b):
                db.update(b["id"], details_checked=time.time())
                filled += 1
                continue
        try:
            if await wanted.fill_from_audible(b) or changed:
                filled += 1
        except audible.AudibleError as e:
            raise HTTPException(502, str(e))
    return {"checked": len(batch), "filled": filled, "from_audiobookshelf": from_abs,
            "remaining": len(todo) - len(batch)}


@app.get("/api/tidy/book/{book_id}")
async def tidy_book_preview(book_id: int):
    """Where Tidy would move one book under the folder layout, or why it can't. Moves nothing."""
    if not db.get(book_id):
        raise HTTPException(404, "That book isn't in the library.")
    found = await asyncio.to_thread(tidy.preview, config.load(), "library", _busy())
    row = next((r for r in found["books"] if r["id"] == book_id), None)
    if row is None:
        raise HTTPException(409, "Only a finished book with files in the library can be tidied.")
    return {**row, "root": found["root"]}


@app.post("/api/tidy/book/{book_id}")
async def tidy_book(book_id: int):
    """Move one book into the folder layout: the same move, checks and Undo as Tidy library."""
    if tidy.JOB.running:
        raise HTTPException(409, "Tidying is already under way. Try again when it's done.")
    settings = config.load()
    tidy.JOB = job = tidy.Job(running=True, total=1)
    try:
        await asyncio.to_thread(tidy.apply, settings, [book_id], "library", _busy(), False, False, job)
    finally:
        tidy.finished(job)
    if job.moved:
        await _worker()._notify_audiobookshelf(settings, "all")
    if job.failed:
        raise HTTPException(409, job.failed[0]["error"])
    return {"moved": job.moved, "book": db.get(book_id)}


@app.get("/api/tidy/status")
async def tidy_status():
    return await asyncio.to_thread(tidy.JOB.as_dict)


@app.post("/api/tidy/apply")
async def tidy_apply(body: TidyOptions):
    if tidy.JOB.running:
        raise HTTPException(409, "Tidying is already under way.")
    if not body.books:
        raise HTTPException(400, "Pick at least one book to move.")
    tidy.JOB = job = tidy.Job(running=True, total=len(body.books))
    settings = config.load()

    async def run() -> None:
        try:
            await asyncio.to_thread(tidy.apply, settings, body.books[:10000], body.prefer, _busy(),
                                    body.tags, body.sidecars, job)
            if job.moved:
                await _worker()._notify_audiobookshelf(settings, "all")
        except Exception as e:  # never leave the job looking busy forever
            log.exception("Tidy library failed")
            job.failed.append({"id": None, "title": "", "error": f"Unexpected error: {e}"})
        finally:
            tidy.finished(job)

    _background(run())
    return job.as_dict()


@app.post("/api/tidy/undo")
async def tidy_undo():
    if tidy.JOB.running:
        raise HTTPException(409, "Wait for tidying to finish first.")
    settings = config.load()
    result = await asyncio.to_thread(tidy.undo, settings, _busy())
    if result["back"]:
        await _worker()._notify_audiobookshelf(settings, "all")
    tidy.JOB = tidy.Job(undone=result["back"], failed=[{"id": None, "title": f["path"], "error": f["error"]} for f in result["failed"]],
                        finished_at=time.time())
    return {**result, "undo": len(db.last_tidy_batch()[1])}


# ---- authors and series ----------------------------------------------------------


@app.get("/api/authors/search")
async def author_search(q: str):
    if len(q.strip()) < 2:
        return []
    try:
        return await audible.search_authors(q.strip())
    except audible.AudibleError as e:
        raise HTTPException(502, str(e))


@app.get("/api/follows")
async def follows():
    books = db.list_books()
    return [{**f, "known": len(f["known"]), **wanted.follow_counts(f, books)} for f in db.list_follows()]


class Follow(BaseModel):
    kind: str
    asin: str
    name: str = ""
    add_existing: bool = False


def _follows_allowed(request: Request) -> None:
    """Following adds books on its own, so while requests need approval, only admins follow."""
    if _needs_approval(getattr(request.state, "user", None)):
        raise HTTPException(403, "Ask an admin to follow this. Following adds books by itself, and your requests "
                                 "need approval.")


@app.post("/api/follows")
async def add_follow(body: Follow, request: Request):
    _follows_allowed(request)
    if body.kind not in ("author", "series"):
        raise HTTPException(400, "You can follow an author or a series.")
    try:
        f, added = await wanted.follow(body.kind, body.asin, body.name, body.add_existing)
    except audible.AudibleError as e:
        raise HTTPException(502, str(e))
    if added:
        _background(_auto_search_now())
    return {**f, "known": len(f["known"]), "added": added}


async def _auto_search_now() -> None:
    try:
        if await wanted.auto_search():
            _worker().poke()
    except Exception:
        pass


def _follow_or_404(follow_id: int) -> dict:
    f = db.get_follow(follow_id)
    if not f:
        raise HTTPException(404, "You're not following that any more.")
    return f


@app.get("/api/follows/{follow_id}")
async def follow_detail(follow_id: int):
    f = _follow_or_404(follow_id)
    try:
        if f["kind"] == "author":
            info = await audible.author(f["asin"])
            found = await audible.tidy_series(await audible.author_books(f["asin"], f["name"]))
        else:
            info = {"description": ""}
            _, found = await audible.series_books(f["asin"])
    except audible.AudibleError as e:
        raise HTTPException(502, str(e))
    books = db.list_books()
    # Books already in Audiobookshelf count as yours, even though Narratarr didn't fetch them.
    shelf = wanted.owned_index(await audiobookshelf.owned(config.load()))
    for b in found:
        lib = wanted.in_library(b["asin"], b["title"], b["author"], books)
        b["library"] = {"id": lib["id"], "status": lib["status"]} if lib else None
        b["abs"] = not lib and wanted.in_owned(b, shelf)
    return {**f, "known": len(f["known"]), "description": info.get("description", ""), "books": found,
            **wanted.follow_counts(f, books)}


@app.post("/api/follows/{follow_id}/want-all")
async def want_all(follow_id: int, request: Request):
    _follows_allowed(request)
    f = _follow_or_404(follow_id)
    detail = await follow_detail(follow_id)
    added = sum(1 for b in detail["books"] if not b["library"] and not b.get("abs") and wanted.add_wanted(b))
    if added:
        _background(_auto_search_now())
    return {"added": added, "name": f["name"]}


@app.delete("/api/follows/{follow_id}")
async def unfollow(follow_id: int, request: Request, remove_wanted: bool = False):
    _follows_allowed(request)
    f = _follow_or_404(follow_id)
    if remove_wanted:
        books = db.list_books()
        mine = {b["id"] for b in books if b["status"] == "wanted" and b["source"] == "audible"}
        for b in books:
            if b["id"] in mine and wanted.follow_counts(f, [b])["wanted"]:
                db.delete(b["id"])
    db.delete_follow(follow_id)
    return {"ok": True}


# ---- updates ------------------------------------------------------------------------


@app.get("/api/updates")
async def update_status(force: bool = False):
    return await updates.status(force)


@app.get("/api/changelog")
async def get_changelog():
    return {"markdown": updates.changelog(), "current": updates.current_version()}


class Update(BaseModel):
    version: str


@app.post("/api/updates/apply")
async def apply_update(body: Update):
    if not re.fullmatch(r"\d+\.\d+\.\d+", body.version):
        raise HTTPException(400, "That doesn't look like a version number.")
    try:
        return await updates.apply(body.version)
    except RuntimeError as e:
        raise HTTPException(400, str(e))


# ---- settings -------------------------------------------------------------


# What listeners see of the settings: enough for the app to know what's set up, no addresses or keys.
LISTENER_SETTINGS = (
    "rd_configured", "ad_configured", "tb_configured", "pm_configured", "brave_configured", "prowlarr_configured", "torznab_configured", "indexer_configured",
    "usenet_configured", "torrent_configured",
    "usenet_client", "torrent_client", "smart_search", "search_provider", "audible_region", "audible_extra_regions",
    "check_updates",
    "auto_search", "auto_search_hours", "listener_approval", "languages", "found_needs_approval",
)


@app.get("/api/settings")
async def get_settings(request: Request):
    public = config.load().public()
    if request.state.user["role"] == "admin":
        return public
    return {k: v for k, v in public.items() if k in LISTENER_SETTINGS}


@app.put("/api/settings")
async def put_settings(changes: dict):
    changes = {k: v for k, v in changes.items() if k not in config.SERVER_ONLY}  # see hardcover.py
    try:
        return config.update(changes).public()
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---- Hardcover: the Want to Read shelf comes to Wanted (see hardcover.py) ----


@app.get("/api/hardcover")
async def hardcover_status():
    s = config.load()
    return {"available": hardcover.available(), "connected": bool(s.hardcover_refresh_token or s.hardcover_access_token),
            "user": s.hardcover_user, "sync": s.hardcover_sync, "format": s.hardcover_format,
            "last_sync": hardcover.last_sync, "recent": db.hardcover_recent()}


@app.post("/api/hardcover/connect")
async def hardcover_connect():
    try:
        return await hardcover.start()
    except hardcover.HardcoverError as e:
        raise HTTPException(400, str(e))


@app.post("/api/hardcover/poll")
async def hardcover_poll():
    return await hardcover.poll()


@app.post("/api/hardcover/sync")
async def hardcover_sync_now():
    if not hardcover.available():
        raise HTTPException(400, "This copy of Narratarr hasn't been registered with Hardcover yet.")
    try:
        result = await hardcover.record(wanted.sync_hardcover())
    except hardcover.Busy as e:
        raise HTTPException(409, str(e))
    except Exception as e:  # noqa: BLE001 - hardcover.record has written down what went wrong
        raise HTTPException(502, str(e) if isinstance(e, (hardcover.HardcoverError, audible.AudibleError))
                            else "Couldn't finish checking the Hardcover shelf. Try again later.")
    if result["added_ids"]:
        _background(_hardcover_search())
    return {k: v for k, v in result.items() if k != "added_ids"}


async def _hardcover_search() -> None:
    """New Wanted books from the shelf are searched the way the automatic search does it: a few at a time,
    only books already out, and only with an indexer set up."""
    try:
        if config.load().auto_search and await wanted.auto_search():
            _worker().poke()
    except Exception:
        log.exception("Searching for books from Hardcover failed")


@app.post("/api/hardcover/retry")
async def hardcover_retry():
    """Look again at the shelf books Audible didn't have, on the next check."""
    return {"forgotten": db.hardcover_forget("not_found")}


@app.post("/api/hardcover/disconnect")
async def hardcover_disconnect():
    await hardcover.disconnect()  # the list of shelf books already handled stays, so reconnecting doesn't re-add them
    hardcover.last_sync.clear()
    return {"ok": True}


@app.post("/api/settings/test-brave")
async def test_brave():
    s = config.load()
    try:
        res = await brave.search("dune", s.brave_api_key, s.abb_base_url)
    except brave.BraveError as e:
        raise HTTPException(400, str(e))
    return {"results": len(res["items"])}


@app.post("/api/settings/test-prowlarr")
async def test_prowlarr():
    s = config.load()
    try:
        return await Prowlarr(s.prowlarr_url, s.prowlarr_api_key).status(s.prowlarr_ebook_categories)
    except ProwlarrError as e:
        raise HTTPException(400, str(e))


class RegionProbe(BaseModel):
    region: str = ""


@app.post("/api/settings/test-audnex-region")
async def test_audnex_region(body: RegionProbe):
    """Fetch one known ASIN from one storefront, so a user can see which of their regions answer."""
    from .ratings.audnex import AudnexProvider, AudnexUnavailable

    region = (body.region or "").strip().lower()
    if region not in config.AUDNEX_REGIONS:
        raise HTTPException(400, f"'{region}' isn't an Audible storefront Audnex serves.")
    provider = AudnexProvider(ratings.get_store(), regions=[region])
    try:
        return await provider.check_region(PROBE_ASIN, region)
    except AudnexUnavailable as e:
        return {"region": region, "ok": False, "reason": str(e)}


@app.post("/api/settings/test-torznab")
async def test_torznab():
    s = config.load()
    try:
        return await Torznab(s.torznab_url, s.torznab_api_key, s.torznab_categories).status()
    except TorznabError as e:
        raise HTTPException(400, str(e))


@app.get("/api/download-clients")
async def download_clients():
    """The configured clients, secrets masked, plus what the UI needs to offer in a picker."""
    s = config.load()
    out = []
    for entry in downloaders.entries(s):
        row = entry.public()
        row["default"] = entry.id == s.default_client
        out.append(row)
    return {
        "clients": out,
        "default_client": s.default_client,
        "debrid_fallback_client": s.debrid_fallback_client,
        # Where a release with no matching rule goes, per protocol: what the cards show as Default.
        "defaults": {"torrent": routing.default_for(s, "torrent"), "usenet": routing.default_for(s, "usenet")},
        "types": [{"type": t, "label": downloaders.LABELS[t], "delivery": downloaders.DELIVERY[t]}
                  for t in downloaders.DELIVERY],
    }


class ClientProbe(BaseModel):
    id: str = ""
    entry: dict | None = None


async def _debrid_account(entry) -> dict:
    """What a debrid service says about the account behind a key, in one line for the Test button."""
    async with downloaders.client_for(entry) as cloud:
        user = await cloud.user()
    if entry.type == "realdebrid":
        until = str(user.get("expiration") or "")[:10]
        return {"summary": f"Connected as {user.get('username')} · {user.get('type')}" + (f" until {until}" if until else "")}
    if entry.type == "alldebrid":
        u = _ad_user(user)
        if not u["premium"] and not u["trial"]:
            raise ClientError(f"Connected as {u['username']}, but the account isn't premium. AllDebrid needs premium for torrents.")
        return {"summary": f"Connected as {u['username']} · {'free trial' if u['trial'] else 'premium'}"}
    if entry.type == "torbox":
        u = _tb_user(user)
        return {"summary": "Connected" + (f" as {u['email']}" if u["email"] else "") + (f" · {u['plan']} plan" if u["plan"] else "")}
    if not user.get("premium"):
        raise ClientError("Connected, but the account isn't premium. Premiumize needs premium for torrents.")
    return {"summary": "Connected · premium"}


@app.post("/api/settings/test-download-client")
async def test_download_client(body: ClientProbe):
    """Prove one client can reach its daemon. Accepts an unsaved entry so Test works before Save.

    A masked secret in an unsaved entry is filled from the saved client with the same id, under the
    same rule saving uses: only while it still points at the same machine.
    """
    s = config.load()
    raw = body.entry
    if not raw and body.id:
        raw = next((c for c in s.clients if c.get("id") == body.id), None)
    try:
        cleaned = config.validate_clients([raw]) if isinstance(raw, dict) and raw.get("type") else []
    except ValueError as e:
        raise HTTPException(400, str(e))
    if cleaned:
        cleaned = config._merge_client_secrets(cleaned, s.clients)
    entry = downloaders.entry_from_dict(cleaned[0]) if cleaned else None
    if entry is None:
        raise HTTPException(400, "Pick a client type first.")
    if not entry.configured:
        need = "its API key" if entry.is_debrid else "its address"
        raise HTTPException(400, f"{entry.label} needs {need} filled in first.")
    try:
        if entry.is_debrid:
            return {"label": entry.label, **await _debrid_account(entry)}
        async with downloaders.client_for(entry) as client:
            return {"label": client.label, "version": await client.version()}
    except (ClientError, AllDebridError, TorBoxError, PremiumizeError, RealDebridError) as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, f"Couldn't reach {entry.label}.")


@app.get("/api/indexers")
async def indexers():
    """The indexers the user's sources actually advertise, for the routing picker.

    Populated from Prowlarr and from the Torznab indexer's own caps, because a rule that names an
    indexer nobody advertises can never match and would look like a broken feature.
    """
    s = config.load()
    names: list[str] = []
    notes: list[str] = []
    if s.prowlarr_url and s.prowlarr_api_key:
        try:
            names += await Prowlarr(s.prowlarr_url, s.prowlarr_api_key).offering() or []
        except ProwlarrError as e:
            notes.append(f"Prowlarr: {e}")
    if s.torznab_url and s.torznab_api_key:
        try:
            names.append((await Torznab(s.torznab_url, s.torznab_api_key, s.torznab_categories).status())["title"])
        except TorznabError as e:
            notes.append(f"Torznab: {e}")
    # A source that names no indexer on its releases is routed by its own name instead. That is
    # AudiobookBay always, and a Torznab feed whose items carry no indexer of their own. Prowlarr
    # always names the indexer, so "Prowlarr" itself could never match and isn't offered.
    names.append(get_source("audiobookbay").label)
    if s.torznab_url and s.torznab_api_key:
        names.append(get_source("torznab").label)
    return {"indexers": sorted({n for n in names if n}, key=str.lower), "notes": notes}


class RouteProbe(BaseModel):
    indexer: str = ""
    kind: str = "audiobook"
    protocol: str = ""


@app.post("/api/routing/test")
async def test_route(body: RouteProbe):
    """What would take a sample release, and with which arguments. Grabs nothing."""
    s = config.load()
    entry_for = {e.id: e for e in downloaders.entries(s)}
    decision = routing.resolve(s, body.indexer, body.kind or "audiobook", body.protocol)
    entry = entry_for.get(decision.client_id)
    return {
        "client": decision.client_id,
        "client_label": entry.label if entry else "",
        "delivery": entry.delivery if entry else "",
        "rule": decision.rule,
        "reason": decision.reason,
        "problems": decision.problems,
        "args": {
            "category": decision.label or (entry.category if entry else ""),
            "save_path": decision.save_path or (entry.save_path if entry else ""),
        },
    }


@app.get("/api/routing/coverage")
async def routing_coverage():
    """Which indexers no rule covers, and rules naming a client that no longer exists."""
    s = config.load()
    advertised = (await indexers())["indexers"]
    cov = routing.coverage(s, advertised)
    return {**cov, "indexers": advertised, "rules": routing.routes(s)}


@app.post("/api/settings/test-client/{name}")
async def test_client(name: str):
    s = config.load()
    try:
        if name in downloaders.USENET_CLIENTS:
            factory = downloaders.usenet_client
        elif name in ("qbittorrent", "transmission", "deluge"):
            factory = downloaders.torrent_client
        else:
            raise HTTPException(404, "Unknown download client.")
        async with factory(s, name=name) as client:
            return {"version": await client.version(), "label": client.label}
    except ClientError as e:
        raise HTTPException(400, str(e))


@app.post("/api/settings/test-rd")
async def test_rd():
    try:
        async with RealDebrid(config.load().rd_api_key) as rd:
            user = await rd.user()
    except RealDebridError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach Real-Debrid.")
    return {
        "username": user.get("username"),
        "type": user.get("type"),
        "expiration": user.get("expiration"),
        "points": user.get("points"),
    }


def _ad_user(user: dict) -> dict:
    until = user.get("premiumUntil")
    return {
        "username": user.get("username"),
        "premium": bool(user.get("isPremium")),
        "trial": bool(user.get("isTrial")),
        "premium_until": until if isinstance(until, int) and until > 0 else None,  # seconds since 1970
    }


@app.post("/api/settings/test-ad")
async def test_ad():
    try:
        async with AllDebrid(config.load().ad_api_key) as ad:
            return _ad_user(await ad.user())
    except AllDebridError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach AllDebrid.")


# Connecting AllDebrid with a short code: the user enters it on alldebrid.com and AllDebrid hands us
# a new API key. The code's private half ("check") stays here; the browser only ever sees the code.
_ad_pin: dict = {}


@app.post("/api/settings/alldebrid/pin")
async def ad_pin_start():
    try:
        pin = await alldebrid.pin_start()
    except AllDebridError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach AllDebrid.")
    _ad_pin.clear()
    _ad_pin.update(pin, expires=time.time() + pin["expires_in"])
    return {"pin": pin["pin"], "user_url": pin["user_url"], "expires_in": pin["expires_in"]}


class PinCheck(BaseModel):
    pin: str


@app.post("/api/settings/alldebrid/pin/check")
async def ad_pin_check(body: PinCheck):
    if not _ad_pin or body.pin != _ad_pin["pin"]:
        raise HTTPException(400, "That code isn't the latest one. Choose Connect AllDebrid again.")
    if time.time() > _ad_pin["expires"]:
        _ad_pin.clear()
        raise HTTPException(400, alldebrid.ERRORS["PIN_EXPIRED"])
    try:
        key = await alldebrid.pin_check(_ad_pin["pin"], _ad_pin["check"])
    except AllDebridError as e:
        if e.code in ("PIN_EXPIRED", "PIN_INVALID"):
            _ad_pin.clear()
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        return {"connected": False}  # a blip; the page keeps asking
    if not key:
        return {"connected": False}
    _ad_pin.clear()
    config.update({"ad_api_key": key, "torrent_client": "alldebrid"})  # connecting it is choosing it
    try:
        async with AllDebrid(key) as ad:
            user = _ad_user(await ad.user())
    except (AllDebridError, httpx.HTTPError) as e:
        # Connected, but the key can't be used from here yet (e.g. AllDebrid wants this location approved).
        user = {"warning": str(e) if isinstance(e, AllDebridError) else "Couldn't reach AllDebrid to check the account."}
    return {"connected": True, **user, "settings": config.load().public()}


# ---- TorBox and Premiumize ----------------------------------------------------------


def _tb_user(user: dict) -> dict:
    plans = {0: "Free", 1: "Essential", 2: "Pro", 3: "Standard"}
    until = str(user.get("premium_expires_at") or "")
    return {
        "email": user.get("email"),
        "plan": plans.get(user.get("plan"), "") if isinstance(user.get("plan"), int) else "",
        "premium": bool(user.get("is_subscribed")) or user.get("plan") not in (0, None),
        "premium_until": until[:10] or None,  # a date, like 2026-12-31
    }


@app.post("/api/settings/test-tb")
async def test_tb():
    try:
        async with TorBox(config.load().tb_api_key) as tb:
            return _tb_user(await tb.user())
    except TorBoxError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach TorBox.")


# Connecting TorBox with a short code, like AllDebrid's: the device code stays here, the browser only sees the code.
_tb_code: dict = {}


@app.post("/api/settings/torbox/code")
async def tb_code_start():
    try:
        code = await torbox.device_start()
    except TorBoxError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach TorBox.")
    _tb_code.clear()
    _tb_code.update(code, expires=time.time() + code["expires_in"])
    return {"code": code["code"], "user_url": code["url"], "expires_in": code["expires_in"], "interval": code["interval"]}


class CodeCheck(BaseModel):
    code: str


@app.post("/api/settings/torbox/code/check")
async def tb_code_check(body: CodeCheck):
    if not _tb_code or body.code != _tb_code["code"]:
        raise HTTPException(400, "That code isn't the latest one. Choose Connect TorBox again.")
    if time.time() > _tb_code["expires"]:
        _tb_code.clear()
        raise HTTPException(400, "That code has expired. Choose Connect TorBox to get a new one.")
    try:
        key = await torbox.device_check(_tb_code["device_code"])
    except TorBoxError as e:
        if e.code == "EXPIRED":
            _tb_code.clear()
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        return {"connected": False}  # a blip; the page keeps asking
    if not key:
        return {"connected": False}
    _tb_code.clear()
    config.update({"tb_api_key": key, "torrent_client": "torbox"})  # connecting it is choosing it
    try:
        async with TorBox(key) as tb:
            user = _tb_user(await tb.user())
    except (TorBoxError, httpx.HTTPError) as e:
        user = {"warning": str(e) if isinstance(e, TorBoxError) else "Couldn't reach TorBox to check the account."}
    return {"connected": True, **user, "settings": config.load().public()}


@app.post("/api/settings/test-pm")
async def test_pm():
    try:
        async with Premiumize(config.load().pm_api_key) as pm:
            return await pm.user()
    except PremiumizeError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach Premiumize.")


# ---- notifications ------------------------------------------------------------


class NotifierIn(BaseModel):
    name: str | None = None
    kind: str | None = None
    url: str | None = None
    token: str | None = None
    headers: list[dict] | None = None
    body: str | None = None
    events: list[str] | None = None
    enabled: bool | None = None


@app.get("/api/settings/notifications")
async def notifications():
    return {
        "items": [notify.public(n) for n in notify.load()],
        "events": notify.EVENTS,
        "kinds": notify.KINDS,
        "variables": notify.VARIABLES,
        "default_body": notify.DEFAULT_BODY,
    }


@app.get("/api/settings/notifications/events")
async def notification_events(event: str = "", q: str = "", before: int | None = None, limit: int = 50):
    """The event log: what Narratarr announced (the lines in docker logs), and where each one was sent."""
    if event and event not in notify.EVENTS:
        raise HTTPException(400, "Unknown event.")
    return notify.events(event, q, before, limit)


@app.get("/api/settings/notifications/events.log")
async def notification_events_log():
    stamp = time.strftime("%Y-%m-%d")
    return Response(notify.events_log(), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="narratarr-events-{stamp}.log"'})


@app.post("/api/settings/notifications")
async def add_notifier(body: NotifierIn):
    try:
        return notify.public(notify.create(body.model_dump(exclude_none=True)))
    except notify.NotifyError as e:
        raise HTTPException(400, str(e))


@app.put("/api/settings/notifications/{nid}")
async def change_notifier(nid: int, body: NotifierIn):
    try:
        n = notify.update(nid, body.model_dump(exclude_none=True))
    except notify.NotifyError as e:
        raise HTTPException(400, str(e))
    if n is None:
        raise HTTPException(404, "That destination is gone.")
    return notify.public(n)


@app.delete("/api/settings/notifications/{nid}")
async def remove_notifier(nid: int):
    if not notify.delete(nid):
        raise HTTPException(404, "That destination is gone.")
    return {"ok": True}


@app.post("/api/settings/notifications/{nid}/test")
async def test_notifier(nid: int):
    try:
        error = await notify.test(nid)
    except notify.NotifyError as e:
        raise HTTPException(404, str(e))
    if error:
        raise HTTPException(400, error)
    return notify.public(notify.get(nid))


# ---- Audiobookshelf -----------------------------------------------------------


class FindServer(BaseModel):
    address: str = ""  # empty: look on this machine, in Docker, then across the home network
    sweep: bool = True


@app.post("/api/audiobookshelf/find")
async def abs_find(body: FindServer):
    try:
        if body.address.strip():
            servers = await audiobookshelf.find_at(body.address)
        else:
            servers = await audiobookshelf.find_nearby(body.sweep)
    except AudiobookshelfError as e:
        raise HTTPException(400, str(e))
    for server in servers:
        server["public"] = await asyncio.to_thread(audiobookshelf.is_public, server["url"])
        server["insecure"] = server["public"] and server["url"].startswith("http://")
    reason = ""
    if not servers:  # say why, and what to type instead
        reason = await audiobookshelf.why_not(body.address) if body.address.strip() else audiobookshelf.nothing_nearby()
    return {"servers": servers, "reason": reason}


class SignIn(BaseModel):
    url: str
    username: str
    password: str
    allow_insecure: bool = False


@app.post("/api/audiobookshelf/sign-in")
async def abs_sign_in(body: SignIn):
    """Trade the user's ABS login for an API key, once. The password is used for this request only."""
    url = body.url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "The Audiobookshelf address must start with http:// or https://")
    if not body.allow_insecure and await asyncio.to_thread(audiobookshelf.insecure, url):
        raise HTTPException(400, "This address is on the internet without https, so your password could be read on the way.")
    try:
        async with Audiobookshelf(url) as server:
            token = await server.sign_in(body.username, body.password)
        async with Audiobookshelf(url, token) as server:
            libraries = await server.libraries()
    except AudiobookshelfError as e:
        raise HTTPException(400, str(e))
    s = config.load()
    library_id = s.audiobookshelf_library_id
    if url != s.audiobookshelf_url or not any(lib["id"] == library_id for lib in libraries):
        library_id = audiobookshelf.pick_library(libraries, str(Path(s.library_dir).expanduser()))
    s = config.update({"audiobookshelf_url": url, "audiobookshelf_token": token, "audiobookshelf_library_id": library_id})
    return {"libraries": libraries, "library_id": library_id, "settings": s.public()}


@app.get("/api/audiobookshelf/libraries")
async def abs_libraries():
    s = config.load()
    try:
        async with Audiobookshelf(s.audiobookshelf_url, s.audiobookshelf_token) as server:
            return {"libraries": await server.libraries(), "library_id": s.audiobookshelf_library_id,
                    "ebook_library_id": s.audiobookshelf_ebook_library_id}
    except AudiobookshelfError as e:
        raise HTTPException(400, str(e))


@app.post("/api/settings/test-audiobookshelf")
async def test_audiobookshelf():
    s = config.load()
    try:
        async with Audiobookshelf(s.audiobookshelf_url, s.audiobookshelf_token) as server:
            status = await server.status()
            libraries = await server.libraries()
    except AudiobookshelfError as e:
        raise HTTPException(400, str(e))
    library = next((lib for lib in libraries if lib["id"] == s.audiobookshelf_library_id), None)
    if not library:
        raise HTTPException(400, "Connected, but no library is chosen. Pick the one Narratarr's books go into.")
    return {"version": status["version"], "library": library["name"]}


@app.get("/api/audiobookshelf/guide")
async def abs_guide():
    """What the setup guide needs to fill in this machine's own paths and guess the setup."""
    s = config.load()
    info = {
        "install": updates.install_kind(), "os": platform.system().lower(),
        "library_dir": str(Path(s.library_dir).expanduser()),
        "connected": bool(s.audiobookshelf_url and s.audiobookshelf_token), "url": s.audiobookshelf_url,
        "where": "", "nearby": False, "libraries": [], "library_id": s.audiobookshelf_library_id, "error": "",
    }
    if s.audiobookshelf_url:
        info["where"] = await asyncio.to_thread(audiobookshelf.where, s.audiobookshelf_url)
    if info["where"] not in ("here", "docker"):
        # Reached through a public or LAN address, but also answering on this machine: the same server.
        info["nearby"] = bool(await audiobookshelf.find_nearby(sweep=False))
    if info["connected"]:
        try:
            async with Audiobookshelf(s.audiobookshelf_url, s.audiobookshelf_token) as server:
                info["libraries"] = await server.libraries()
        except AudiobookshelfError as e:
            info["error"] = str(e)
    return info


class Check(BaseModel):
    scan: bool = True


@app.post("/api/audiobookshelf/check")
async def abs_check(body: Check):
    """Whether Audiobookshelf can see the books Narratarr has downloaded."""
    s = config.load()
    if not (s.audiobookshelf_url and s.audiobookshelf_token and s.audiobookshelf_library_id):
        raise HTTPException(400, "Connect Audiobookshelf and pick a library first.")
    books = [b for b in db.list_books() if b["status"] == "completed" and b["path"]]
    library_dir = str(Path(s.library_dir).expanduser().resolve())
    try:
        async with Audiobookshelf(s.audiobookshelf_url, s.audiobookshelf_token) as server:
            library = next((lib for lib in await server.libraries() if lib["id"] == s.audiobookshelf_library_id), None)
            if not library:
                raise AudiobookshelfError("Audiobookshelf doesn't know that library any more. Pick it again.")
            # Ebooks filed apart with {kind} live in their own library: each kind is checked against its own.
            ebook_lib = s.audiobookshelf_ebook_library_id if s.audiobookshelf_ebook_library_id != library["id"] else ""
            groups = ([(library["id"], [b for b in books if wanted.kind_of(b) != "ebook"]),
                       (ebook_lib, [b for b in books if wanted.kind_of(b) == "ebook"])] if ebook_lib
                      else [(library["id"], books)])
            if body.scan and books:
                for library_id, group in groups:
                    if group:
                        await server.scan(library_id)
            # A scan runs in the background, so look a few times while it finds things.
            for attempt in range(6 if body.scan and books else 1):
                if attempt:
                    await asyncio.sleep(1.5)
                parts = [audiobookshelf.compare(group, library_dir, await server.items(library_id))
                         for library_id, group in groups if group]
                result = {"books": sum(r["books"] for r in parts), "seen": sum(r["seen"] for r in parts),
                          "missing": [t for r in parts for t in r["missing"]][:5],
                          "seen_at": next((r["seen_at"] for r in parts if r["seen_at"]), "")} if parts else \
                    audiobookshelf.compare([], library_dir, [])
                if result["seen"] == result["books"]:
                    break
    except AudiobookshelfError as e:
        raise HTTPException(400, str(e))
    return {**result, "library": library["name"], "folders": library["folders"]}


# ---- accounts ---------------------------------------------------------------------


class Credentials(BaseModel):
    username: str
    password: str
    code: str = ""  # the setup code, when creating the first admin from outside the home network


def _signed_in(request: Request, user: dict) -> JSONResponse:
    resp = JSONResponse({"user": user})
    resp.set_cookie(value=users.start_session(user["id"]), max_age=users.SESSION_SECONDS, **auth.cookie_args(request))
    return resp


@app.get("/api/auth/status")
async def auth_status(request: Request):
    setup = users.count() == 0
    return {
        "setup": setup,
        "setup_code_needed": setup and not auth.is_local(request),
        "user": None if setup else auth.current_user(request),
    }


@app.post("/api/auth/setup")
async def auth_setup(body: Credentials, request: Request):
    """Create the first admin. Only possible while there are no accounts at all."""
    if users.count():
        raise HTTPException(409, "Narratarr already has an admin. Sign in instead.")
    if auth.too_many_tries(request):
        raise HTTPException(429, "Too many tries. Wait ten minutes and try again.")
    if not auth.is_local(request) and not hmac.compare_digest(body.code.strip(), auth.setup_code()):
        auth.failed_try(request)
        raise HTTPException(403, "That setup code isn't right. It's in Narratarr's log (docker logs narratarr).")
    try:
        user = users.create(body.username, body.password, "admin")
    except users.UserError as e:
        raise HTTPException(400, str(e))
    return _signed_in(request, user)


@app.post("/api/auth/login")
async def auth_login(body: Credentials, request: Request):
    ticket = auth.start_try(request, body.username)
    if ticket is None:
        raise HTTPException(429, "Too many tries. Wait ten minutes and try again.")
    user = await asyncio.to_thread(users.authenticate, body.username, body.password)
    if not user:
        raise HTTPException(401, "That username and password don't match.")
    auth.forgive(ticket)
    return _signed_in(request, user)


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    users.end_session(request.cookies.get(auth.COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


def _signed_in_with_password(request: Request) -> dict:
    """Managing apps needs a real sign-in: the home-network shortcut would let anyone on the
    network see and sign out the owner's apps."""
    me = users.session_user(request.cookies.get(auth.COOKIE, ""))
    if me is None:
        raise HTTPException(403, "Sign in with your password to manage apps.")
    return me


@app.get("/api/auth/apps")
async def my_apps(request: Request):
    """Apps signed in to this account through the API (see tokens.py)."""
    return tokens.grants(_signed_in_with_password(request)["id"])


@app.delete("/api/auth/apps/{grant_id}")
async def revoke_app(grant_id: int, request: Request):
    if not tokens.revoke(grant_id, _signed_in_with_password(request)["id"]):
        raise HTTPException(404, "That app isn't signed in to your account.")
    return {"ok": True}


class NewPassword(BaseModel):
    current: str
    password: str


@app.put("/api/auth/password")
async def change_own_password(body: NewPassword, request: Request):
    me = request.state.user
    ticket = auth.start_try(request, me["username"])  # a stolen session mustn't mean unlimited guesses
    if ticket is None:
        raise HTTPException(429, "Too many tries. Wait ten minutes and try again.")
    if not await asyncio.to_thread(users.authenticate, me["username"], body.current):
        raise HTTPException(400, "Your current password isn't right.")
    auth.forgive(ticket)
    try:
        users.set_password(me["id"], body.password)  # signs out everywhere, so sign this browser back in
    except users.UserError as e:
        raise HTTPException(400, str(e))
    return _signed_in(request, me)


class NewUser(BaseModel):
    username: str
    password: str
    role: str = "listener"


class UserChange(BaseModel):
    role: str | None = None
    password: str | None = None


@app.get("/api/users")
async def list_users():
    return users.all_users()


@app.post("/api/users")
async def add_user(body: NewUser):
    try:
        return users.create(body.username, body.password, body.role)
    except users.UserError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/users/{user_id}")
async def change_user(user_id: int, body: UserChange):
    if not users.get(user_id):
        raise HTTPException(404, "No such user.")
    try:
        if body.role:
            users.set_role(user_id, body.role)
        if body.password:
            users.set_password(user_id, body.password)
    except users.UserError as e:
        raise HTTPException(400, str(e))
    return users.get(user_id)


@app.delete("/api/users/{user_id}")
async def remove_user(user_id: int):
    if not users.get(user_id):
        raise HTTPException(404, "No such user.")
    try:
        users.delete(user_id)
    except users.UserError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}
