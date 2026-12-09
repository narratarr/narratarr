"""Background download pipeline.

For each queued book:
  resolving   - make sure we have the info hash (scrape the book page if needed)
  caching     - hand the magnet to Real-Debrid or AllDebrid and wait for it to finish on their side
  downloading - unrestrict each link and stream the files to a temp folder
  organizing  - unzip, move into the library, add cover/description, notify Audiobookshelf

Releases can also go to the user's own download clients instead: Usenet NZBs to
SABnzbd or NZBGet, torrents to qBittorrent, Transmission or Deluge. Narratarr waits for
the client to finish, then brings the files into the library: moved for Usenet,
hard-linked or copied for torrents so they can keep seeding.

Local imports (books the user already has) are copied or moved in from a folder.

Ebooks go through the same steps, but only one file is kept (see ebooks.py), and it goes
into the audiobook's folder when the library has the same book as an audiobook, so
Audiobookshelf shows the two together. An ebook's path is its file, not a folder.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path

import httpx

from . import audible, audiobookshelf, cachecheck, config, hardcover, db, downloaders, ebooks, importer, layout, media, notify, routing, safefetch, wanted
from .downloaders import ClientError, bad_release, is_bad_release
from .alldebrid import AllDebridError
from .premiumize import PremiumizeError
from .torbox import TorBoxError
from .realdebrid import RealDebrid, RealDebridError
from .sources import Details, ProwlarrError, get_source
from .sources.prowlarr import fetch
from .sources.torznab import fetch as torznab_fetch

log = logging.getLogger("narratarr.worker")

POLL_SECONDS = 4
AUTOMATION_SECONDS = 60  # how often to check the import folder
HARDCOVER_SECONDS = 6 * 60 * 60  # how often to look at the Hardcover shelf (a sync costs a request or two)
AUTO_SEARCH_SECONDS = 10 * 60  # how often to look for a few Wanted books
RD_TIMEOUT_SECONDS = 6 * 60 * 60
CLIENT_TIMEOUT_SECONDS = 7 * 24 * 60 * 60  # a torrent with no seeds shouldn't hold a download slot forever
MAX_COVER_BYTES = 20 << 20
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(part: str, fallback: str = "Unknown") -> str:
    part = _UNSAFE.sub("", part).strip().strip(".")
    return " ".join(part.split())[:150] or fallback


def destination(book: dict, settings: config.Settings) -> Path:
    root = Path(settings.library_dir).expanduser().resolve()
    parts = layout.folders(settings.folder_template, book) or [
        safe_name(book["author"], "Unknown Author"), safe_name(book["title"], "Untitled")]
    dest = root.joinpath(*parts).resolve()
    if root not in dest.parents:
        raise ValueError("Folder template points outside the library folder")
    return dest


def mapped_path(storage: str, settings: config.Settings) -> Path:
    """Translate a folder as a download client sees it into one Narratarr can open (e.g. across containers)."""
    remote, local = settings.path_remote.rstrip("/\\"), settings.path_local.rstrip("/\\")
    if remote and local and storage.startswith(remote) and storage[len(remote):][:1] in ("", "/", "\\"):
        storage = local + storage[len(remote):].replace("\\", "/")
    return Path(storage)


def take(src: Path, into: Path, stop=None) -> None:
    """Move a finished download (a folder or a single file) into our temp folder. Resumable."""
    importer.bring_in(src, into, True, None, stop)


def has_files(folder: Path) -> bool:
    return folder.is_dir() and any(p.is_file() for p in folder.rglob("*"))


def free_name(target: Path) -> Path:
    """'Dune.m4b' -> 'Dune (2).m4b' if the first is taken, and so on."""
    n = 2
    while target.exists():
        target = target.with_name(f"{target.stem} ({n}){target.suffix}")
        n += 1
    return target


def tmp_dir(book: dict, settings: config.Settings) -> Path:
    # Keyed by id *and* origin, so a leftover from a reset database can't be mistaken for this book's.
    tag = hashlib.sha1(book["source_url"].encode()).hexdigest()[:8]
    return Path(settings.library_dir).expanduser() / ".narratarr-tmp" / f"{book['id']}-{tag}"


def _companion_folder(book: dict, books: list[dict], root: Path) -> Path | None:
    """The folder the same book's other format lives in, when this one can join it there.

    An ebook joins its audiobook's folder. An audiobook joins the folder an ebook download
    made, but only one holding nothing except that ebook and its cover and description:
    never a folder of the user's own, like an author folder imported where it was. Either
    way it has to be a folder in the library that no other book claims.
    """
    if layout.separates_kinds(config.load().folder_template):
        return None  # the layout keeps audiobooks and ebooks in separate folders
    other = wanted.companion(book, books)
    if not other or not other.get("path") or other["status"] != "completed":
        return None
    path = Path(other["path"]).resolve()
    folder = path if wanted.kind_of(other) == "audiobook" else path.parent
    if folder == root or root not in folder.parents or not folder.is_dir():
        return None
    if wanted.kind_of(book) == "audiobook":
        if other["import_mode"] == "inplace" or any(
            p != path and not ebooks.sidecar(p) and not ebooks.clutter(p) for p in folder.iterdir()
        ):
            return None
    for b in books:
        if b["id"] in (book["id"], other["id"]) or not b["path"]:
            continue
        p = Path(b["path"]).resolve()
        if p == folder or folder in p.parents or p in folder.parents:
            return None
    return folder


def staging_for(dest: Path) -> Path:
    """Where a new book folder is put together before it appears (see Worker._organize)."""
    return dest.with_name(f".{dest.name}.narratarr-part")


def unstage(book: dict) -> None:
    """Bring a half-filed book's hidden folder into view, where it would have been before staging existed.

    Run when a book is removed mid-filing, so the usual rules about which files to keep apply to them."""
    if not book.get("path"):
        return
    dest = Path(book["path"])
    staged = staging_for(dest)
    if not staged.is_dir():
        return
    try:
        staged.rename(dest)
        return
    except OSError:
        pass
    dest.mkdir(parents=True, exist_ok=True)
    for item in sorted(staged.iterdir()):
        target = dest / item.name
        shutil.move(str(item), str(free_name(target) if target.exists() else target))
    shutil.rmtree(staged, ignore_errors=True)


def unique_destination(book: dict, settings: config.Settings) -> Path:
    """The book's folder: the one it already lives in, its other format's, or a fresh one nobody else uses.

    Two books can resolve to the same folder (a template like "{author}", or two editions
    with the same title), and the library may hold folders Narratarr never made. Sharing
    one would mix files and let "delete files" on one book wipe another's. The one exception
    is the same book in both formats, which Audiobookshelf expects in one folder.
    """
    root = Path(settings.library_dir).expanduser().resolve()
    ebook = wanted.kind_of(book) == "ebook"
    own = Path(book["path"]).resolve() if book.get("path") else None
    if own and ebook:
        own = own.parent
    if own and root in own.parents and own.is_dir():
        return own  # downloading again goes back where the book already lives
    books = db.list_books()
    shared = _companion_folder(book, books, root)
    if shared:
        return shared
    dest = destination(book, settings)
    taken = {Path(b["path"]).resolve() for b in books if b["path"] and b["id"] != book["id"]}
    if ebook and any(t in dest.parents and t != root for t in taken):
        # A book lives in a folder above this one (say, audio straight in an author folder from an older
        # "{author}" template): go beside it as "Author - Title" rather than into it.
        dest = root / safe_name(f"{book['author']} - {book['title']}" if book["author"] else book["title"])
    base, n = dest, 2
    while dest in taken or any(dest in t.parents for t in taken) or has_files(dest):
        dest = base.with_name(f"{base.name} ({n})")
        n += 1
    return dest


def readable_error(e: Exception) -> str:
    """An error message fit for the UI: no request URLs (they can carry tokens)."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"The download server answered with an error ({e.response.status_code})."
    if isinstance(e, httpx.TimeoutException):
        return "The download timed out. Check your connection and try again."
    if isinstance(e, httpx.HTTPError):
        return "Couldn't reach the download server. Check your connection and try again."
    return str(e) or type(e).__name__


def link_into(src: Path, into: Path, stop=None) -> None:
    """Bring a finished torrent into our temp folder without disturbing it, so it can keep seeding.

    Hard links cost no extra space when the library is on the same drive; otherwise we copy.
    """
    files = [src] if src.is_file() else [p for p in src.rglob("*") if p.is_file()]
    for f in files:
        if stop is not None and stop.is_set():
            return
        target = into / (f.name if src.is_file() else f.relative_to(src))
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.hardlink_to(f)
        except OSError:
            shutil.copy2(f, target)


def extract_zip(archive: Path, into: Path) -> None:
    into = into.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            target = (into / member.filename).resolve()
            if into != target and into not in target.parents:
                raise ValueError(f"Unsafe path in archive: {member.filename}")
        zf.extractall(into)
    archive.unlink()


class Worker:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        # transport is injectable so tests can fake Real-Debrid and file hosts.
        self.running: dict[int, asyncio.Task] = {}
        self.threads: dict[int, asyncio.Future] = {}  # file work in progress, which a cancel can't interrupt
        self.stops: dict[int, threading.Event] = {}
        self._transport = transport
        self._abs_paths: dict[tuple, tuple] = {}  # (server, library, folder) -> how Audiobookshelf's paths map to ours
        self._loop_task: asyncio.Task | None = None
        self._auto_task: asyncio.Task | None = None
        self._wake = asyncio.Event()

    # ---- scheduling -------------------------------------------------------

    def start(self) -> None:
        self._loop_task = asyncio.create_task(self._loop())
        self._auto_task = asyncio.create_task(self._automation())

    async def stop(self) -> None:
        tasks = [t for t in [self._loop_task, self._auto_task, *self.running.values()] if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Shielded file/progress work survives task cancellation. Finish it before
        # shutdown returns, just as cancel_and_wait does for an individual book.
        await asyncio.gather(*list(self.threads.values()), return_exceptions=True)

    def poke(self) -> None:
        self._wake.set()

    def cancel(self, book_id: int) -> bool:
        if book_id in self.stops:
            self.stops[book_id].set()
        task = self.running.get(book_id)
        if task:
            task.cancel()
            return True
        return False

    async def cancel_and_wait(self, book_id: int) -> None:
        """Cancel a book's job and wait until it has really stopped touching files."""
        self.cancel(book_id)
        pending = [t for t in (self.running.get(book_id), self.threads.get(book_id)) if t]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _in_thread(self, book_id: int, fn, *args):
        """Run file work in a thread. It keeps going if the task is cancelled, so track it."""
        fut = asyncio.ensure_future(asyncio.to_thread(fn, *args, self.stops.get(book_id)))
        self.threads[book_id] = fut
        fut.add_done_callback(lambda _: self.threads.pop(book_id, None))
        return await asyncio.shield(fut)

    async def _loop(self) -> None:
        while True:
            try:
                limit = config.load().max_concurrent
                while len(self.running) < limit:
                    book = db.next_queued(set(self.running))
                    if not book:
                        break
                    self._spawn(book)
            except Exception:
                log.exception("Scheduler error")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=3)
            except TimeoutError:
                pass

    async def _automation(self) -> None:
        """Background chores: the import folder, automatic searches for Wanted books, followed authors."""
        last_search = last_follow = 0.0
        last_hardcover = time.monotonic() - HARDCOVER_SECONDS + 5 * 60  # first look five minutes after starting
        while True:
            try:
                await self.watch_folder()
                now = time.monotonic()
                if now - last_search >= AUTO_SEARCH_SECONDS:
                    last_search = now
                    if await wanted.auto_search():
                        self.poke()
                if now - last_follow >= 30 * 60:
                    last_follow = now
                    if await wanted.refresh_due():
                        if await wanted.auto_search():
                            self.poke()
                if now - last_hardcover >= HARDCOVER_SECONDS:
                    last_hardcover = now
                    if await self.sync_hardcover():
                        if await wanted.auto_search():
                            self.poke()
            except Exception:
                log.exception("Automation error")
            await asyncio.sleep(AUTOMATION_SECONDS)

    async def sync_hardcover(self) -> int:
        """The Hardcover shelf, now and then while it's connected. Returns how many books came to Wanted."""
        s = config.load()
        if not (s.hardcover_sync and (s.hardcover_refresh_token or s.hardcover_access_token) and hardcover.available()):
            return 0
        try:
            result = await hardcover.record(wanted.sync_hardcover())
        except hardcover.Busy:
            return 0  # Check now is already doing it
        except Exception as e:  # noqa: BLE001 - hardcover.record has noted it for Settings
            log.warning("Hardcover check: %s", e)
            return 0
        return result["added"]

    async def watch_folder(self) -> int:
        """Queue any finished book that has appeared in the import folder."""
        s = config.load()
        root = Path(s.import_folder).expanduser() if s.import_folder else None
        if not root or not root.is_dir():
            return 0
        library = Path(s.library_dir).expanduser().resolve()
        if root.resolve() == library or library in root.resolve().parents or root.resolve() in library.parents:
            log.warning("The import folder and the library folder overlap; not watching it.")
            return 0
        known = {b["path"] for b in db.list_books() if b["path"]}
        queued = 0
        for found in await asyncio.to_thread(importer.scan, root):
            path = Path(found["path"])
            url = importer.url_for(path)
            if str(path) in known or db.get_by_url(url) or not importer.quiet_for(path, 120):
                continue  # already a library book, already handled, or still being copied in
            db.insert(importer.as_book(found, "move", "queued"))
            queued += 1
        if queued:
            self.poke()
        return queued

    def _spawn(self, book: dict) -> None:
        book_id = book["id"]
        db.update(book_id, status="resolving", error="", detail="Starting…", progress=0)
        self.stops[book_id] = threading.Event()
        task = asyncio.create_task(self._run(book_id))
        self.running[book_id] = task
        task.add_done_callback(lambda _: (self.running.pop(book_id, None), self.stops.pop(book_id, None), self.poke()))

    async def _run(self, book_id: int) -> None:
        book = db.get(book_id)
        # Imports aren't downloads, and a download picking up again after a restart already said so.
        announce = bool(book) and book["source"] != "local"
        if announce and not (book["client_job_id"] or book["rd_torrent_id"]):
            notify.emit("grabbed", book)
        try:
            await self.process(book_id)
        except asyncio.CancelledError:
            raise
        except (
            RealDebridError, AllDebridError, TorBoxError, PremiumizeError, ClientError, ProwlarrError, httpx.HTTPError, ValueError, OSError, zipfile.BadZipFile
        ) as e:
            log.warning("Book %s failed: %s", book_id, readable_error(e))
            db.update(book_id, status="failed", error=readable_error(e), speed=0, detail="")
            if is_bad_release(e) and announce and await self._try_another_release(book_id):
                return  # another release is on its way (or waiting for approval), and said so itself
        except Exception as e:
            log.exception("Book %s crashed", book_id)
            db.update(book_id, status="failed", error=f"Unexpected error: {e}", speed=0, detail="")
        else:
            return
        if announce and (failed := db.get(book_id)):
            notify.emit("failed", failed, error=failed["error"])

    async def _try_another_release(self, book_id: int) -> bool:
        """The release itself failed (a dead torrent, a failed repair, no audio in it). Remember it, so
        nothing picks it again, then look for another release of the book once and take the best sure
        match, the same way automatic search would. Only for that kind of failure: a setup problem (an
        unreachable client, a folder Narratarr can't see) would only fail the same way again.

        Returns True when another release was grabbed or is waiting for approval."""
        book = db.get(book_id)
        if not book or not book.get("release_url"):
            return False
        failed = [f for f in book.get("failed_releases") or [] if f.get("url") != book["release_url"]]
        failed.append({"url": book["release_url"], "info_hash": (book.get("info_hash") or "").lower(),
                       "error": book.get("error") or "", "at": time.time()})
        db.update(book_id, failed_releases=failed[-50:])
        settings = config.load()
        if not settings.retry_failed_downloads or book.get("failed_retries", 0) >= wanted.MAX_FAILED_RETRIES:
            return False
        if get_source(book["source"]).delivery == "direct":
            return False  # LibriVox and the like have one copy of a book: there's no other release
        error = book.get("error") or ""
        try:
            pick = await wanted.search_and_grab(db.get(book_id), hold=settings.found_needs_approval)
        except Exception as e:  # no indexer reachable right now: leave it failed, a person can retry
            log.info("Book %s: couldn't look for another release: %s", book_id, e)
            db.update(book_id, status="failed", error=error)
            return False
        if not pick:
            db.update(book_id, status="failed", error=f"{error} Looked for another release, but none was a sure match.")
            return False
        db.update(book_id, failed_retries=book.get("failed_retries", 0) + 1,
                  search_note=f"The last release failed ({error}), so Narratarr picked another.")
        log.info("Book %s: the release failed, so it took another: %s", book_id, pick.get("release") or pick.get("title"))
        self.poke()
        return True

    # ---- pipeline ---------------------------------------------------------

    async def process(self, book_id: int) -> None:
        book = db.get(book_id)
        if book is None:
            return
        if book["source"] == "local":
            return await self._process_import(book)
        source = get_source(book["source"])
        if source.delivery == "direct":
            await self._process_direct(book, source)
        elif source.delivery == "wanted":
            raise ValueError("Pick a release for this book first: open it and choose Find releases.")
        else:
            settings = config.load()
            # A source that names no indexer per release (AudiobookBay) is routed by its own name, the
            # same name Discover's chip and the Settings picker use.
            indexer = book["indexer"] or source.label
            decision = routing.resolve(settings, indexer, wanted.kind_of(book), book["protocol"])
            chosen = downloaders.entry_from_dict(
                next((c for c in settings.clients if c.get("id") == decision.client_id), {}) or {}
            )
            # One line, every grab, whether a rule matched or not.
            log.info("Book %s (%s, kind %s): %s", book["id"], indexer or "unknown indexer",
                     wanted.kind_of(book), decision.reason)
            for problem in decision.problems:
                log.warning("Book %s: %s", book["id"], problem)
            if decision.matched and chosen is None:
                raise ValueError(f"A route sent this release to '{decision.client_id}', which does not exist. "
                                 "Fix it under Settings → Downloads → Routing.")
            if chosen is None:
                # Nothing usable, but there may be a client that was saved before anyone filled it
                # in. Naming it is the difference between "add a download client" and "your Deluge
                # needs an address".
                proto = "usenet" if book["protocol"] == "usenet" else "torrent"
                drafts = [e for e in downloaders.entries(settings) if e.delivery == proto and not e.configured]
                if drafts:
                    def needs(e) -> str:
                        if e.is_debrid:
                            return "API key"
                        return "address and API key" if e.type == "sabnzbd" else "address"
                    if len(drafts) == 1:
                        e = drafts[0]
                        raise ValueError(f"{e.label} isn't set up yet. Add its {needs(e)} under "
                                         "Settings → Downloads, then grab this again.")
                    names = ", ".join(e.label for e in drafts[:-1]) + f" and {drafts[-1].label}"
                    raise ValueError(f"{names} aren't set up yet. Fill them in under Settings → Downloads, "
                                     "then grab this again.")
                if book["protocol"] == "usenet":
                    raise ValueError("Nothing can take a Usenet release: add SABnzbd or NZBGet under "
                                     "Settings → Downloads.")
                raise ValueError("Add a download client in Settings before grabbing anything.")

            if chosen.delivery == "usenet":
                await self._process_usenet(book, chosen, decision)
            elif chosen.is_debrid:
                await self._process_torrent(book, source, chosen, decision)
            else:
                await self._process_torrent_client(book, source, chosen, decision)

    def _fresh_tmp(self, book: dict, settings: config.Settings) -> Path:
        tmp = tmp_dir(book, settings)
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        return tmp

    async def _finish(self, book: dict, tmp: Path, settings: config.Settings, **extra) -> None:
        book = await self._fill_before_filing(book, settings)
        db.update(book["id"], status="organizing", progress=100, speed=0, detail="Organizing files…")
        dest = await self._organize(book, tmp, settings)
        db.update(
            book["id"], status="completed", path=str(dest), progress=100, speed=0, detail="",
            completed_at=time.time(), **extra,
        )
        if book["source"] != "local":
            notify.emit("completed", db.get(book["id"]))
        await self._notify_audiobookshelf(settings, wanted.kind_of(book), placed=dest)

    async def _fill_before_filing(self, book: dict, settings: config.Settings) -> dict:
        """With the setting on, a download's missing series, narrators and year come from Audible before
        its folder is named. Only empty details are filled, and a failed lookup never fails the download."""
        if not (settings.fill_details_before_filing and book["source"] != "local" and wanted.missing_details(book)):
            return book
        db.update(book["id"], detail="Looking up missing details on Audible…")
        try:
            changed = await wanted.fill_from_audible(book)
        except Exception as e:  # noqa: BLE001 - a lookup is a nicety; the files are already here
            log.warning("Book %s: couldn't look up missing details before filing: %s", book["id"], e)
            return book
        if changed:
            log.info("Book %s: filled in %s from Audible before filing", book["id"], ", ".join(changed))
        return db.get(book["id"]) or book

    async def _process_direct(self, book: dict, source) -> None:
        """Free sources (LibriVox, Old-Time Radio): plain HTTPS downloads, no Real-Debrid."""
        settings = config.load()
        book_id = book["id"]
        if not book["files"]:
            db.update(book_id, detail="Reading book page…")
            details = await source.details(book["source_url"])
            if not details.files:
                raise ValueError("This item has no downloadable audio files.")
            db.update(book_id, files=details.files)
            book = db.get(book_id)

        db.update(book_id, status="downloading", progress=0, detail="Starting download…")
        files = [
            # Keep sub-folder names in the file name so same-named files don't collide.
            {"filename": f["name"].replace("/", " - "), "filesize": f.get("size", 0), "download": f["url"]}
            for f in book["files"]
        ]
        tmp = self._fresh_tmp(book, settings)
        await self._download(book_id, files, tmp)
        await self._finish(book, tmp, settings)

    async def _process_torrent(self, book: dict, source, entry, decision) -> None:
        """Torrents through a cloud service (Real-Debrid, AllDebrid, TorBox or Premiumize): it fetches them, we download
        the files."""
        settings = config.load()
        book_id = book["id"]
        async with downloaders.client_for(entry, self._transport) as cloud:
            # A job id is only reused on the service that made it (AllDebrid's are stored as "ad:<id>").
            stored = book["rd_torrent_id"]
            mine = stored.startswith(cloud.prefix) and (cloud.prefix or ":" not in stored)
            job_id = stored[len(cloud.prefix):] if stored and mine else ""
            if job_id and not await cloud.exists(job_id):
                job_id = ""
            if not job_id:
                # Before anything is fetched: a grab that already went to a local client carries on there.
                if await self._resume_local(book, source, decision, settings):
                    return
                kind, payload = await self._torrent_payload(book, source, settings)
                diverted = await self._fall_back_if_uncached(
                    book, source, entry, decision, cloud, kind, payload, settings
                )
                if diverted:
                    # The local client owns this download now; it keeps seeding.
                    return
                job_id = await cloud.add(kind, payload)
                db.update(book_id, rd_torrent_id=cloud.prefix + job_id)

            db.update(book_id, status="caching", detail=f"Sent to {cloud.label}")
            await self._wait_for_cloud(cloud, book_id, job_id)

            db.update(book_id, status="downloading", progress=0, detail="Preparing download…")
            direct = await cloud.direct_files(job_id)
            tmp = self._fresh_tmp(book, settings)
            await self._download(book_id, direct, tmp)

            remove = getattr(settings, cloud.delete_setting)
            if remove:
                try:
                    await cloud.remove(job_id)
                except (RealDebridError, AllDebridError, TorBoxError, PremiumizeError, httpx.HTTPError):
                    log.info("Couldn't remove torrent %s from %s", job_id, cloud.label)

        await self._finish(book, tmp, settings, rd_torrent_id="" if remove else cloud.prefix + job_id)

    async def _resume_local(self, book, source, decision, settings) -> bool:
        """A grab that already went to a local client (and then Narratarr restarted, say) carries on there.

        Asking the cloud service again could get a different answer and start the same book on both.
        This only resumes a job the local client still has; it never adds one, and fetches nothing.
        """
        prior = next((e for e in downloaders.entries(settings) if e.id == book.get("download_client")), None)
        if not (book.get("client_job_id") and prior is not None and not prior.is_debrid and prior.delivery == "torrent"):
            return False
        async with downloaders.client_for(prior, self._transport) as client:
            still_there = bool(await self._resume_job(client, book, prior.id))
        if still_there:
            await self._process_torrent_client(book, source, prior, decision)
        return still_there

    async def _fall_back_if_uncached(self, book, source, entry, decision, cloud, kind, payload, settings) -> bool:
        """Send an uncached release to the user's own torrent client so it downloads and seeds.

        Only an explicit "I do not have it" diverts the grab. Unknown or unavailable is
        reported on the book and the release stays on the cloud service: a provider
        having a bad minute must not silently reroute somebody's download, and an empty
        answer is not the same as a miss.
        """
        chosen_id = settings.debrid_fallback_client
        if not chosen_id:
            return False

        fallback = next((e for e in downloaders.entries(settings) if e.id == chosen_id), None)
        if fallback is None or fallback.is_debrid or fallback.delivery != "torrent":
            db.update(book["id"], detail=(
                f"Not cached, and the fallback client ({chosen_id}) isn't a torrent client "
                f"Narratarr can use. Sending it to {cloud.label} instead."
            ))
            return False

        infohash = wanted.info_hash_of(book) or cachecheck.infohash_from_payload(kind, payload)
        state, reason = await cachecheck.torrent_state(cloud, infohash)

        if state != cachecheck.UNCACHED:
            # cached: nothing to say, the release is exactly what we wanted.
            # unknown / unavailable: say why it did not divert, then carry on.
            if state != cachecheck.CACHED:
                db.update(book["id"], detail=f"{reason} Sending it to {cloud.label}.")
            return False

        log.info("Book %s: %s; sending it to %s to download and seed", book["id"], reason, fallback.label)
        db.update(book["id"], detail=(
            f"{reason} Sending it to {fallback.label} instead, so it downloads from the "
            f"swarm and seeds for others. The torrent stays in {fallback.label}."
        ))
        # The payload already fetched goes along, so a private tracker sees one grab, not two.
        await self._process_torrent_client(db.get(book["id"]) or book, source, fallback, decision, (kind, payload))
        return True

    async def _torrent_payload(self, book: dict, source, settings: config.Settings) -> tuple[str, str | bytes]:
        """What to hand a torrent client: ("magnet", uri) or ("torrent", .torrent bytes)."""
        book_id = book["id"]
        if book["download_url"] and not (book["info_hash"] and book["trackers"]):
            # Fetch the .torrent (or magnet) from the indexer that listed it: either there's no info
            # hash, or a magnet built from the hash would carry no trackers. A trackerless magnet
            # leaves the client hunting for peers over DHT ("Downloading metadata" for hours), and
            # never works on a private tracker. Torznab needs its own address, key and key param.
            try:
                if book.get("source") == "torznab":
                    db.update(book_id, detail="Fetching the torrent from your indexer…")
                    kind, payload = await torznab_fetch(
                        book["download_url"], settings.torznab_url, settings.torznab_api_key, self._transport
                    )
                else:
                    db.update(book_id, detail="Fetching the torrent from Prowlarr…")
                    kind, payload = await fetch(
                        book["download_url"], settings.prowlarr_url, settings.prowlarr_api_key, self._transport
                    )
            except ProwlarrError as e:
                if not book["info_hash"]:
                    raise
                # The hash alone still works on public trackers, just slowly. Say so rather than stop.
                log.info("Book %s: couldn't fetch the torrent from the indexer (%s); using its info hash", book_id, e)
                db.update(book_id, detail=f"{e} Trying the release's info hash instead, which can be slow to start.")
            else:
                if kind == "nzb":
                    raise ProwlarrError("This is a Usenet release, not a torrent.")
                return kind, payload

        if not book["info_hash"]:
            db.update(book_id, detail="Reading book page…")
            details = await source.details(book["source_url"])
            if not details.info_hash:
                raise ValueError("This listing doesn't show an info hash.")
            db.update(book_id, info_hash=details.info_hash, trackers=details.trackers)
            book = db.get(book_id)

        magnet = Details(
            url=book["source_url"], title=book["title"], info_hash=book["info_hash"], trackers=book["trackers"]
        ).magnet()
        return "magnet", magnet

    async def _resume_job(self, client, book: dict, name: str) -> str:
        """The client's id for this book's job, if the client still has it (e.g. after a restart)."""
        job_id = book["client_job_id"]
        if job_id and book["download_client"] == name and await client.job(job_id) is not None:
            return job_id
        return ""

    async def _process_usenet(self, book: dict, entry, decision) -> None:
        """Usenet releases: hand the NZB to SABnzbd or NZBGet, wait, then move in what it unpacked."""
        settings = config.load()
        book_id = book["id"]
        name = entry.id
        tmp = tmp_dir(book, settings)
        leftover = bool(book["client_job_id"]) and has_files(tmp)  # an interrupted run got this far
        async with downloaders.client_for(entry, self._transport) as client:
            job_id = await self._resume_job(client, book, name)
            if not job_id and leftover:
                job_id = ""
                return await self._finish(book, tmp, settings, client_job_id="")
            if not job_id:
                if not book["download_url"]:
                    raise ValueError("This release has no NZB link. Search for it again.")
                db.update(book_id, detail="Fetching the NZB from Prowlarr…")
                kind, nzb = await fetch(
                    book["download_url"], settings.prowlarr_url, settings.prowlarr_api_key, self._transport
                )
                if kind != "nzb":
                    raise ProwlarrError("The indexer sent a torrent for this Usenet release.")
                label = safe_name(f"{book['author']} - {book['title']}" if book["author"] else book["title"])
                job_id = await client.add_nzb(nzb, f"{label}.nzb", label, entry.category)
                db.update(book_id, download_client=name, client_job_id=job_id)

            db.update(book_id, status="downloading", progress=0, detail=f"Sent to {client.label}")
            try:
                folder = await self._wait_for_client(client, book_id, job_id, settings)
            except ValueError:
                if not leftover:
                    raise
                folder = None  # an earlier run already moved everything out of the client's folder
            if leftover:
                tmp.mkdir(parents=True, exist_ok=True)
            else:
                tmp = self._fresh_tmp(book, settings)
            if folder is not None:
                await self._in_thread(book_id, take, folder, tmp)

        await self._finish(book, tmp, settings, client_job_id="")
        try:
            async with downloaders.client_for(entry, self._transport) as client:
                await client.forget(job_id)
        except ClientError:
            log.info("Couldn't clear job %s from the Usenet client's history", job_id)

    async def _process_torrent_client(self, book: dict, source, entry, decision, fetched=None) -> None:
        """Torrents through the user's own qBittorrent, Transmission or Deluge. The torrent keeps seeding afterwards.
        `fetched` is a (kind, payload) already in hand, so the indexer isn't asked twice."""
        settings = config.load()
        book_id = book["id"]
        name = entry.id
        async with downloaders.client_for(entry, self._transport) as client:
            job_id = await self._resume_job(client, book, name)
            if not job_id:
                kind, payload = fetched or await self._torrent_payload(book, source, settings)
                tag = f"narratarr-{book_id}"
                # A route may set its own label and save path; otherwise the client's own apply.
                job_id = await client.add(
                    kind, payload, tag, decision.label or entry.category, decision.save_path or entry.save_path
                )
                db.update(book_id, download_client=name, client_job_id=job_id, info_hash=book["info_hash"] or job_id)

            db.update(book_id, status="downloading", progress=0, detail=f"Sent to {client.label}")
            folder = await self._wait_for_client(client, book_id, job_id, settings)
            if wanted.kind_of(book) == "ebook":
                if not ebooks.ebook_files(folder):
                    raise bad_release(ValueError("The torrent finished, but there's no ebook in it."))
            elif not (folder.is_file() and folder.suffix.lower() in media.AUDIO_TYPES) and not media.audio_files(folder):
                raise bad_release(ValueError("The torrent finished, but there are no audio files in it."))
            tmp = self._fresh_tmp(book, settings)
            db.update(book_id, detail="Copying files from the torrent…")
            await self._in_thread(book_id, link_into, folder, tmp)

        await self._finish(book, tmp, settings)

    async def _wait_for_client(self, client, book_id: int, job_id: str, settings: config.Settings) -> Path:
        """Poll a download client until the job is done; returns the finished files as Narratarr sees them."""
        started = time.monotonic()
        while True:
            if time.monotonic() - started > CLIENT_TIMEOUT_SECONDS:
                raise bad_release(ClientError(f"{client.label} hasn't finished this download in a week. It may have no seeds."))
            job = await client.job(job_id)
            if job is None:
                raise ClientError(f"{client.label} no longer has this download. It may have been removed there.")
            if job.state == "failed":
                raise bad_release(ClientError(job.error or f"{client.label} couldn't finish this download."))
            if job.state == "completed":
                folder = mapped_path(job.path, settings)
                if not job.path or not folder.exists():
                    raise ValueError(
                        f"{client.label} saved this book to {job.path or 'a folder it did not name'}, but Narratarr "
                        "can't see that folder. If they run in separate containers, give both the same downloads "
                        "folder, or set the path mapping in Settings."
                    )
                return folder
            db.update(book_id, progress=job.progress, speed=job.speed, detail=job.detail)
            await asyncio.sleep(POLL_SECONDS)

    async def _process_import(self, book: dict) -> None:
        """Books the user already has: copy or move them in from a folder on this computer."""
        settings = config.load()
        book_id = book["id"]
        src = importer.path_of(book["source_url"])
        moving = book["import_mode"] == "move"
        # A move that was interrupted has files in the temp folder already; never wipe those.
        tmp = tmp_dir(book, settings)
        resumed = moving and has_files(tmp)
        if not resumed:
            tmp = self._fresh_tmp(book, settings)
        if not src.exists():
            if resumed:
                return await self._finish(book, tmp, settings, source_url=f"{book['source_url']}#imported-{int(time.time())}")
            raise ValueError(f"{src} isn't there any more.")
        db.update(book_id, status="downloading", progress=0, detail="Moving files in…" if moving else "Copying files…")

        def report(done: int, total: int, name: str) -> None:
            db.update(book_id, progress=done * 100 / max(total, 1), detail=f"{'Moving' if moving else 'Copying'} {name}")

        await self._in_thread(book_id, importer.bring_in, src, tmp, moving, report)
        # Once moved, the original path is free again for a different book dropped there later.
        extra = {"source_url": f"{book['source_url']}#imported-{int(time.time())}"} if moving else {}
        await self._finish(book, tmp, settings, **extra)

    async def _wait_for_cloud(self, cloud, book_id: int, job_id: str) -> None:
        started = time.monotonic()
        while True:
            state = await cloud.poll(job_id)
            if state["done"]:
                return
            db.update(book_id, progress=state["progress"], speed=state["speed"], detail=state["detail"])
            if time.monotonic() - started > RD_TIMEOUT_SECONDS:
                raise bad_release(TimeoutError(f"Timed out waiting for {cloud.label}. The torrent may have no seeders."))
            await asyncio.sleep(POLL_SECONDS)

    async def _download(self, book_id: int, files: list[dict], tmp: Path) -> None:
        total = sum(int(f.get("filesize") or 0) for f in files) or 1
        done = 0
        last_report, window_start, window_bytes = 0.0, time.monotonic(), 0
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=httpx.Timeout(60, read=120), transport=self._transport
        ) as client:
            for i, f in enumerate(files, 1):
                name = safe_name(f.get("filename") or f"part-{i}")
                async with client.stream("GET", f["download"]) as resp:
                    resp.raise_for_status()
                    with open(free_name(tmp / name), "wb") as out:
                        async for chunk in resp.aiter_bytes(1 << 16):
                            out.write(chunk)
                            done += len(chunk)
                            window_bytes += len(chunk)
                            now = time.monotonic()
                            if now - last_report >= 0.75:
                                speed = int(window_bytes / max(now - window_start, 1e-6))
                                window_start, window_bytes = now, 0
                                # A durable commit can be slow: keep it off the event loop, and
                                # track it so cancel_and_wait cannot leave a late progress write.
                                await self._in_thread(book_id, lambda _stop: db.update(
                                    book_id,
                                    progress=min(100.0, done * 100 / total),
                                    speed=speed,
                                    detail=f"Downloading {i} of {len(files)} · {name}",
                                ))
                                # Start the quiet period after the commit. Otherwise a commit
                                # lasting >= 0.75 s makes every subsequent 64 KiB buffer report.
                                last_report = time.monotonic()

    async def _organize(self, book: dict, tmp: Path, settings: config.Settings) -> Path:
        for archive in list(tmp.glob("*.zip")):
            await asyncio.to_thread(extract_zip, archive, tmp)
        if wanted.kind_of(book) == "ebook":
            return await self._organize_ebook(book, tmp, settings)

        dest = unique_destination(book, settings)
        replacing = bool(book.get("path")) and Path(book["path"]).resolve() == dest  # downloading again
        db.update(book["id"], path=str(dest))  # claim it, so a parallel download can't pick the same folder
        if dest.is_dir() and any(dest.iterdir()):
            # Downloading again, or joining the book's other format: fill the folder that's already there.
            await self._move_into(book, tmp, dest, replace=replacing)
            shutil.rmtree(tmp, ignore_errors=True)
            await self._extras(book, dest)
            await asyncio.to_thread(importer.extract_cover, dest)
            return dest

        # A new folder is put together out of sight and then appears whole, in one rename. Audiobookshelf's
        # folder watcher skips anything under a dot folder, so it never adds a book that's still arriving
        # (which, racing Narratarr's own rescan, left a broken "missing" copy beside the real one). Files an
        # interrupted run already moved in are kept (the rest are still in tmp), and give way to a fresh
        # copy of the same file.
        staged = staging_for(dest)
        staged.mkdir(parents=True, exist_ok=True)
        await self._move_into(book, tmp, staged, replace=True)
        shutil.rmtree(tmp, ignore_errors=True)
        await self._extras(book, staged)
        await asyncio.to_thread(importer.extract_cover, staged)
        try:
            staged.rename(dest)
        except OSError:  # something appeared at dest meanwhile: move in beside it, never over it
            dest.mkdir(parents=True, exist_ok=True)
            await self._move_into(book, staged, dest, replace=False)
            shutil.rmtree(staged, ignore_errors=True)
        return dest

    async def _move_into(self, book: dict, src: Path, folder: Path, replace: bool) -> None:
        """Everything in src into folder. A name that's taken is replaced, or kept with " (2)" added."""
        for item in sorted(src.iterdir()):
            target = folder / item.name
            if target.exists():
                if replace:
                    shutil.rmtree(target) if target.is_dir() else target.unlink()
                else:
                    target = free_name(target)
            await self._in_thread(book["id"], lambda a, b, _stop: shutil.move(a, b), str(item), str(target))

    async def _organize_ebook(self, book: dict, tmp: Path, settings: config.Settings) -> Path:
        """Keep the best ebook file from the download, filed next to its audiobook if the library has one."""
        pick = ebooks.best(await asyncio.to_thread(ebooks.ebook_files, tmp))
        if pick is None:
            raise bad_release(ValueError("The download finished, but there's no ebook in it."))
        folder = unique_destination(book, settings)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{safe_name(book['title'], 'Untitled')}{pick.suffix.lower()}"
        old = Path(book["path"]) if book.get("path") else None
        mine = old is not None and old.parent.resolve() == folder.resolve()  # downloading again
        if not (mine and old.name == target.name):
            target = free_name(target)
        db.update(book["id"], path=str(target))  # claim it, so a parallel download can't pick the same name
        # Staged next to its final name, then swapped in, so a failed move never costs the copy we had.
        staged = folder / f".{target.name}.narratarr-part"
        await self._in_thread(book["id"], lambda a, b, _stop: shutil.move(a, b), str(pick), str(staged))
        staged.replace(target)
        if mine and old.name != target.name and old.is_file():
            old.unlink()  # the earlier download, in another format
        shutil.rmtree(tmp, ignore_errors=True)
        if not media.audio_files(folder):  # the audiobook's own description and cover win when it's there
            await self._extras(book, folder)
            if not any(folder.glob("cover.*")) and target.suffix == ".epub":
                art = await asyncio.to_thread(ebooks.epub_cover, target)
                if art:
                    (folder / ("cover.png" if "png" in art[1] else "cover.jpg")).write_bytes(art[0])
        return target

    async def _extras(self, book: dict, dest: Path) -> None:
        """Description, narrator and cover next to the book. Audiobookshelf picks these up automatically."""
        if book["description"]:
            (dest / "desc.txt").write_text(book["description"])
        if book["narrators"]:
            (dest / "reader.txt").write_text(", ".join(book["narrators"]))
        if book["cover_url"].startswith(("http://", "https://")) and not any(dest.glob("cover.*")):
            # An indexer post's cover address is the uploader's choice: only a public picture is fetched.
            got = await safefetch.fetch_image(book["cover_url"], MAX_COVER_BYTES, self._transport)
            if got:
                data, kind = got
                ext = {"image/png": "png", "image/webp": "webp"}.get(kind, "jpg")
                (dest / f"cover.{ext}").write_bytes(data)

    async def _notify_audiobookshelf(self, settings: config.Settings, kind: str = "audiobook",
                                     placed: Path | None = None) -> None:
        """Let Audiobookshelf know about a new book (`placed`), or rescan every library (kind "all", after Tidy).

        With its folder watcher on, the new book is handed to the watcher rather than rescanning the
        whole library, which would race the watcher and add the book twice."""
        main, ebook = settings.audiobookshelf_library_id, settings.audiobookshelf_ebook_library_id or ""
        if kind == "all":
            libraries = list(dict.fromkeys(x for x in (main, ebook) if x))
        else:
            libraries = [ebook if kind == "ebook" and ebook else main]
        libraries = [x for x in libraries if x]
        if not (settings.audiobookshelf_url and settings.audiobookshelf_token and libraries):
            return
        try:
            async with audiobookshelf.Audiobookshelf(settings.audiobookshelf_url, settings.audiobookshelf_token) as server:
                if placed is not None and kind != "all" and await self._announce(server, settings, libraries[0], placed):
                    return
                for library in libraries:
                    await server.scan(library)
        except audiobookshelf.AudiobookshelfError as e:
            log.warning("Audiobookshelf didn't rescan after this download: %s", e)

    async def _announce(self, server: audiobookshelf.Audiobookshelf, settings: config.Settings,
                        library_id: str, placed: Path) -> bool:
        """Hand a new book to Audiobookshelf's folder watcher. False when it isn't watching, or the path it
        would see the book at can't be worked out, so the caller rescans the library as before."""
        try:
            if not await server.watcher_on():
                return False
            library = next((x for x in await server.libraries() if x["id"] == library_id), None)
            if not library or not library["watched"]:
                return False
            if placed.is_file():
                files = [placed]
            else:  # one audio file per folder is enough: the watcher scans the whole book folder it's in
                firsts: dict[Path, Path] = {}
                for f in await asyncio.to_thread(media.audio_files, placed):
                    firsts.setdefault(f.parent, f)
                files = list(firsts.values())[:20]
            root = str(Path(settings.library_dir).expanduser().resolve())
            key = (settings.audiobookshelf_url, library_id, root)
            if key not in self._abs_paths:  # learned once, from a book both already have
                books = [b for b in db.list_books() if b["status"] == "completed" and b["path"] and b["path"] != str(placed)]
                learned = audiobookshelf.learn_mapping(books, await server.items(library_id))
                if learned is None:
                    return False  # nothing to go by yet: the caller rescans
                self._abs_paths[key] = learned
            paths = [audiobookshelf.their_path(str(f), root, library["folders"], self._abs_paths[key]) for f in files]
            if not paths or not all(paths):
                return False
            for path in paths:
                await server.announce(library_id, path)
            return True
        except audiobookshelf.AudiobookshelfError as e:
            log.info("Couldn't hand the new book to Audiobookshelf's folder watcher (%s); rescanning instead", e)
            return False
