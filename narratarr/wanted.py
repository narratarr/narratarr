"""Wanted books: finding releases for them, picking one automatically, and following authors and series.

A Wanted book that came from a catalog (Audible or Open Library) has no release
yet. Narratarr searches Prowlarr (and LibriVox, for public-domain audiobooks) for
it, scores each result against the book's title and author, and grabs the best one
that a configured download client can handle. Ebooks are searched for in Prowlarr's
ebook categories instead. Followed authors and series add their new books to Wanted
on their own.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from rapidfuzz import fuzz

from . import audible, config, db, downloaders, ebooks, languages, notify
from .search import clean_title, normalize
from .sources import CATALOGS, ProwlarrError, TorznabError, ebook_indexers, ebook_torznab, get_source

log = logging.getLogger("narratarr.wanted")

AUTO_MATCH = 85  # how sure we must be before grabbing a release on our own
SEARCHES_PER_ROUND = 3  # be gentle with indexer API limits
FOLLOW_REFRESH_SECONDS = 12 * 3600
AUDIO_FORMATS = {"M4B", "MP3", "FLAC", "AAC", "M4A", "OGG", "OPUS"}


def kind_of(b: dict) -> str:
    return b.get("kind") or "audiobook"


def release_kind(item: dict) -> str:
    """What a release holds, going by its format: "audiobook", "ebook", or "" when it doesn't say.

    (Prowlarr releases name an audio format first when they have one: "Dune (PDF + M4B)" is an M4B.)"""
    fmt = (item.get("format") or "").upper()
    return "audiobook" if fmt in AUDIO_FORMATS else "ebook" if fmt in ebooks.FORMATS else ""


def main_title(title: str) -> str:
    """'The Final Empire: Mistborn, Book 1' -> 'The Final Empire'."""
    return re.split(r"\s*[:(\[]|\s+-\s+", title, maxsplit=1)[0].strip() or title


# Names that are only ever a franchise, for books whose series isn't known.
_FRANCHISES = {"star wars", "star trek", "doctor who", "warhammer 40 000", "warhammer 40k", "forgotten realms",
               "dragonlance"}
# What follows the colon when it says what kind of book this is, not what it's called.
_DESCRIPTION = re.compile(r"an? .*\b(?:novel|novella|story|adventure|thriller|mystery|romance|memoir)"
                          r"|(?:book|bk|vol|volume|part|no|number) \w+|.*\bedition|unabridged|abridged")


def _split_title(book: dict) -> tuple[str, str]:
    """(the title to look for, what else has to be in a release for it to be this book).

    Usually what's before the colon is the title, and nothing else is needed. But a name can lead with its
    franchise or series: "Star Wars: The Mask of Fear" isn't called "Star Wars", and every Star Wars book by
    the same author would match that. The book's series tells the two apart: "Star Wars: Reign of the Empire"
    makes Star Wars a franchise, and book 3 of "Halo" isn't called "Halo". Book 1 (or a book with no number)
    often does share its series' name, so that name stays, and the rest has to be in the release too."""
    title = book["title"]
    parts = [p.strip() for p in clean_title(title).split(":") if normalize(p)]
    series = [([normalize(p) for p in (s.get("title") or "").split(":") if normalize(p)], _number(s.get("sequence") or ""))
              for s in book.get("series") or [] if isinstance(s, dict)]
    for i in range(len(parts) - 1, 0, -1):
        lead, rest = [normalize(p) for p in parts[:i]], ": ".join(parts[i:])
        if _DESCRIPTION.fullmatch(normalize(rest)):
            continue
        own = main_title(rest)
        if lead[-1] in _FRANCHISES or any(len(names) > i and names[:i] == lead for names, _ in series):
            return own, ""
        places = [place for names, place in series if names[-i:] == lead]  # "Thrawn" is "Star Wars: Thrawn" too
        if places:
            return (own, "") if i > 1 or any(p not in ("", "1") for p in places) else (main_title(title), own)
    return main_title(title), ""


def first_author(author: str) -> str:
    return re.split(r",|&| and ", author or "", maxsplit=1)[0].strip()


# "Book 2", "Vol. 3", "#4" in a release name; a range like "Books 1-3" isn't one book's place.
_MARKER = re.compile(r"\b(?:book|bk|vol|volume|no|number)\.?\s*(\d{1,3}(?:\.\d+)?)\b(?!\s*(?:-|to|&)\s*\d)"
                     r"|#\s*(\d{1,3}(?:\.\d+)?)\b(?!\s*(?:-|to|&)\s*\d)")
_NOT_A_PLACE = {"kbps", "kbs", "kbit", "k", "mb", "gb", "hz", "khz", "cd", "cds", "disc", "discs", "hrs", "hours", "h", "of"}


def _number(x) -> str:
    """'01' -> '1', '1.50' -> '1.5'; '' for anything that isn't a number."""
    try:
        f = float(str(x).strip())
    except ValueError:
        return ""
    return str(int(f)) if f.is_integer() else str(f)


def _place(record: dict) -> str:
    """Where a book sits in its series, from its series details, or ""."""
    series = record.get("series") or []
    first = series[0] if isinstance(series, list) and series and isinstance(series[0], dict) else {}
    return _number(first.get("sequence") or "")


def _number_cap(book: dict, item: dict, title: str) -> int:
    """The most a result may score once the numbers are counted: book 2 of a series isn't book 1.

    Numbers in the book's own title ("Bookname 1", "Fahrenheit 451") have to be in the result. A place in
    the series ("Book 2", "#2", or a number straight after the title) has to be the book's own place when
    that's known; when it isn't, anything past book 1 is left for a person to pick."""
    raw = (item.get("release") or item.get("title") or "").lower()
    words = normalize(raw).split()
    own = re.findall(r"\d+", title)
    if any(n not in words for n in own):
        return 70
    found = {_number(a or b) for a, b in _MARKER.findall(raw)}
    tw = title.split()
    for i in range(len(words) - len(tw)):
        if tw and words[i:i + len(tw)] == tw:
            after = words[i + len(tw)]
            beyond = words[i + len(tw) + 1] if i + len(tw) + 1 < len(words) else ""
            if after.isdigit() and len(after) <= 3 and beyond not in _NOT_A_PLACE:
                found.add(_number(after))
            break
    found -= {_number(n) for n in own} | {""}
    want, theirs = _place(book), _place(item)
    if want and theirs and want != theirs:
        return 70
    if not found:
        return 100
    if want:
        return 100 if want in found else 70
    return 100 if found <= {"1"} else 80


def match(book: dict, item: dict) -> int:
    """0-100: how sure we are that a search result is this book."""
    own, needed = _split_title(book)
    title, needed = normalize(own), normalize(needed)
    author = normalize(first_author(book["author"]))
    if item.get("author"):
        theirs = normalize(main_title(item["title"]))
        if title != normalize(main_title(book["title"])):  # its name may lead with the franchise as well
            theirs = normalize(clean_title(item["title"]))
        t = fuzz.token_set_ratio(title, theirs)
        a = fuzz.token_set_ratio(author, normalize(item["author"])) if author else 50
    else:  # Prowlarr releases are just a name: "Author - Title (Year) [M4B]"
        text = normalize(item.get("release") or item.get("title") or "")
        t = fuzz.partial_ratio(title, text) if len(title) >= 4 else fuzz.token_set_ratio(title, text)
        surname = author.split()[-1] if author else ""
        a = 100 if surname and surname in text.split() else fuzz.partial_ratio(author, text) if author else 50
    if t < 70:
        return round(t * 0.6)
    score = min(round(0.7 * t + 0.3 * a), _number_cap(book, item, title))
    if needed and fuzz.partial_ratio(needed, normalize(item.get("release") or item.get("title") or "")) < 85:
        score = min(score, AUTO_MATCH - 1)  # maybe another book in the series: left for a person to pick
    return min(score, 75) if author and a < 75 else score  # the right title by someone else isn't a match


def usable(item: dict, s: config.Settings) -> bool:
    """Whether a configured download client can fetch this result."""
    if item.get("source") in ("librivox", "oldtimeradio"):
        return True
    if item.get("protocol") == "usenet":
        return downloaders.usenet_configured(s)
    return downloaders.torrent_configured(s)


def _preference(item: dict, kind: str = "audiobook") -> tuple:
    free = item.get("source") in ("librivox", "oldtimeradio")
    favorite = (item.get("format") or "").upper() == ("EPUB" if kind == "ebook" else "M4B")
    seeders = item.get("seeders")
    alive = 1 if seeders is None or seeders > 0 else 0
    return (item["match"] >= 95, alive, free, favorite, seeders if seeders is not None else 50)


async def find_releases(book: dict) -> list[dict]:
    """Search everywhere a book could come from; best candidates first."""
    s = config.load()
    kind = kind_of(book)
    title, author = _split_title(book)[0], first_author(book["author"])
    query = f"{title} {author}".strip()
    wanted_languages = languages.parse(s.languages)
    jobs = {}
    if kind == "audiobook":
        jobs["librivox"] = get_source("librivox").find(title, author)
    if s.prowlarr_url and s.prowlarr_api_key:
        jobs["prowlarr"] = (ebook_indexers() if kind == "ebook" else get_source("prowlarr")).search(query)
    if s.torznab_url and s.torznab_api_key:
        jobs["torznab"] = (ebook_torznab() if kind == "ebook" else get_source("torznab")).search(query)
    if not jobs:
        return []
    results = await asyncio.gather(*jobs.values(), return_exceptions=True)
    found, errors = [], []
    for name, res in zip(jobs, results):
        if isinstance(res, BaseException):
            errors.append(str(res) if isinstance(res, (ProwlarrError, TorznabError)) else f"Couldn't search {name}.")
            continue
        for listing in res.items:
            item = {**listing.to_dict(), "source": name}
            if release_kind(item) not in ("", kind):
                continue  # an indexer filed it under the wrong category
            item["match"] = match(book, item)
            item["usable"] = usable(item, s)
            # What language it's in, from the source or the release name (the book's own words don't count).
            item["language"] = languages.name(item.get("language")) or languages.detect(
                item.get("release") or item.get("title") or "", ignore=f"{book['title']} {book['author']}")
            item["language_ok"] = languages.allowed(item["language"], wanted_languages)
            if item["match"] >= 60:
                found.append(item)
    if not found and errors:
        raise ProwlarrError(errors[0])
    found.sort(key=lambda i: (i["usable"], i["language_ok"], *_preference(i, kind)), reverse=True)
    return found


MAX_FAILED_RETRIES = 2  # releases tried in place of failed ones, per book, before it's left to a person


def info_hash_of(item: dict) -> str:
    return str(item.get("info_hash") or item.get("infohash") or item.get("infoHash") or "").strip().lower()


def avoid(book: dict) -> tuple[set[str], set[str]]:
    """The release links and torrent hashes automatic picking stays away from for this book: what an
    admin turned down, and what failed to download. The same torrent from another indexer fails the same way."""
    failed = book.get("failed_releases") or []
    urls = {*(book.get("skipped_releases") or []), *(f.get("url", "") for f in failed)}
    hashes = {str(f.get("info_hash") or "").lower() for f in failed}
    return urls - {""}, hashes - {""}


def failed_release(book: dict, item: dict) -> str | None:
    """Why this release failed for this book before, or None if it didn't."""
    h = info_hash_of(item)
    for f in book.get("failed_releases") or []:
        if (f.get("url") and f["url"] == item.get("url")) or (h and str(f.get("info_hash") or "").lower() == h):
            return f.get("error") or "It failed to download before."
    return None


def best(found: list[dict], skip: list[str] | set[str] | tuple = (), skip_hashes: set[str] | tuple = ()) -> dict | None:
    """The release to take on our own: usable, in a wanted language, a sure match, not turned down or
    failed before."""
    for item in found:
        if item["url"] in skip or (skip_hashes and info_hash_of(item) in skip_hashes):
            continue
        if item["usable"] and item.get("language_ok", True) and item["match"] >= AUTO_MATCH and item.get("seeders") != 0:
            return item
    return None


async def grab(book_id: int, url: str, source_name: str, status: str = "queued") -> dict:
    """Attach a release to a Wanted book and queue it (or hold it for approval), keeping the book's own metadata."""
    book = db.get(book_id)
    src = get_source(source_name)
    d = await src.details(url)
    db.update(
        book_id,
        source=src.name, release_url=url, protocol=d.protocol, download_url=d.download_url, info_hash=d.info_hash,
        trackers=d.trackers, files=d.files, format=d.format or book["format"], bitrate=d.bitrate,
        size=d.size or book["size"], indexer=d.indexer, release=d.release or d.title,
        description=book["description"] or d.description, cover_url=book["cover_url"] or d.cover_url,
        status=status, error="", detail="", progress=0, client_job_id="", download_client="", rd_torrent_id="",
        search_note="", found_by_search=0,
    )
    return db.get(book_id)


def keep_looking(book: dict) -> dict:
    """Turn down the release a search found for a book and go back to looking. That release is
    remembered, so the next search doesn't pick it again."""
    source = next((n for n in CATALOGS if get_source(n).owns(book["source_url"].split("#")[0])), "")
    if not source:
        raise ValueError("This book didn't come from a catalog, so there's nothing to go back to looking for.")
    skipped = list(dict.fromkeys([*(book.get("skipped_releases") or []), book["release_url"]]))
    db.update(
        book["id"], source=source, status="wanted", release_url="", protocol="", download_url="", info_hash="",
        trackers=[], files=[], indexer="", release="", found_by_search=0, skipped_releases=[u for u in skipped if u],
        error="", detail="", search_note="Turned down a release. Still looking.", last_searched=time.time(),
    )
    return db.get(book["id"])


async def search_and_grab(book: dict, hold: bool = False) -> dict | None:
    """Look for a Wanted book once. Returns the chosen release, or None if nothing good turned up.

    With `hold`, the release isn't downloaded: the book waits under Awaiting approval with it
    picked, and the admins are told, so someone can check its language, format and size first."""
    db.update(book["id"], last_searched=time.time())
    try:
        found = await find_releases(book)
    except ProwlarrError as e:
        db.update(book["id"], search_note=str(e))
        raise
    pick = best(found, *avoid(book))
    if not pick:
        close = [f for f in found if f["match"] >= AUTO_MATCH]
        note = (
            "Found matches, but none your download clients can fetch." if close
            else f"Nothing that matches yet ({len(found)} near misses)." if found else "Nothing found yet."
        )
        if not found and kind_of(book) == "ebook" and (s := config.load()).prowlarr_url and s.prowlarr_api_key:
            indexers = ebook_indexers()
            if await indexers.offering() == []:  # say why, rather than "nothing found" forever
                note = (f"None of your Prowlarr indexers offer ebooks (category {', '.join(indexers.cats)}). "
                        "Add one that does in Prowlarr.")
        db.update(book["id"], search_note=note)
        return None
    if hold:
        await grab(book["id"], pick["url"], pick["source"], "requested")
        db.update(book["id"], found_by_search=1)
        notify.emit("found", db.get(book["id"]))
        return pick
    await grab(book["id"], pick["url"], pick["source"])
    return pick


def _released(b: dict) -> bool:
    try:
        return date.fromisoformat(b.get("released") or "1900-01-01") <= date.today()
    except ValueError:
        return True


def due_for_search() -> list[dict]:
    s = config.load()
    cutoff = time.time() - s.auto_search_hours * 3600
    due = [
        b for b in db.list_books()
        if b["status"] == "wanted" and b["source"] in CATALOGS and _released(b)
        and (b["last_searched"] or 0) < cutoff
    ]
    due.sort(key=lambda b: b["last_searched"] or 0)
    return due[:SEARCHES_PER_ROUND]


async def auto_search() -> int:
    """One round of automatic searching. Returns how many books were grabbed (or held for approval)."""
    s = config.load()
    if not (s.auto_search and ((s.prowlarr_url and s.prowlarr_api_key) or (s.torznab_url and s.torznab_api_key))):
        return 0
    grabbed = 0
    for b in due_for_search():
        try:
            if await search_and_grab(b, hold=s.found_needs_approval):
                grabbed += 1
        except Exception as e:  # one bad search shouldn't stop the round
            log.info("Automatic search for %s failed: %s", b["title"], e)
    return grabbed


# ---- filling in a library book's details from Audible -------------------------


# "Playing for Keeps #1 - Consider Me", "Mistborn, Book 2 - The Well of Ascension", "Discworld Vol. 3: Equal
# Rites": a folder name that leads with its series. Only an explicit marker (#, Book, Vol) counts, so a
# title that merely has a number in it ("Catch-22 - A Novel") is never split.
_SERIES_FIRST = re.compile(
    r"^(?P<series>[^#]+?)\s*(?:#\s*|,?\s+(?:book|bk\.?|vol\.?|volume)\s*)(?P<number>\d+(?:\.\d+)?)\s*[-–—:]\s*(?P<title>\S.*)$",
    re.I)


def series_first(title: str) -> tuple[str, str, str] | None:
    """(series, number, title) when a book's name starts with its series, else None."""
    m = _SERIES_FIRST.match((title or "").strip())
    if not m or not normalize(m["series"]) or not normalize(m["title"]):
        return None
    return m["series"].strip(" -–—,:"), m["number"].lstrip("0") or "0", m["title"].strip()


def _in_series(match: dict, series: str) -> bool:
    want = normalize(audible.series_name(series))
    return any(normalize(audible.series_name(s.get("title") or "")) == want for s in match.get("series") or [])


async def audible_match(book: dict) -> dict | None:
    """Audible's record of this book: by its ASIN when it has one, else the search result whose title
    and author both match. Nothing at all rather than a near miss: a wrong series is worse than none.

    A name that leads with its series ("Playing for Keeps #1 - Consider Me") is also tried as its
    title alone, and then Audible's book has to be in that series too. The match says so in
    `series_first`, the book's name without the series, which the series fields now hold."""
    if book.get("asin"):
        return await audible.book(book["asin"], r=audible.region_from_url(book.get("source_url") or "") or None)
    title, author = main_title(book.get("title") or ""), first_author(book.get("author") or "")
    if not title or not author:
        return None
    found, _ = await audible.search_books(f"{title} {author}")
    hit = next((b for b in found if _titles_match(b["title"], b["author"], book["title"], book["author"])), None)
    if hit or not (split := series_first(book.get("title") or "")):
        return hit
    series, _number, alone = split
    found, _ = await audible.search_books(f"{main_title(alone)} {author}")
    hit = next((b for b in found if _titles_match(b["title"], b["author"], alone, book["author"])
                and _in_series(b, series)), None)
    return {**hit, "series_first": alone} if hit else None


def missing_details(book: dict) -> bool:
    return not (book.get("series") and book.get("narrators") and book.get("released"))


# When names that lead with their series started being understood (0.9.4). A book like that which was
# checked before then gets one more look; after it, each book is still asked only once.
SERIES_FIRST_SINCE = 1793992037


def details_due(book: dict) -> bool:
    """Whether Fill in missing details should ask Audible about this book."""
    if book.get("status") != "completed" or not missing_details(book):
        return False
    checked = book.get("details_checked")
    return not checked or (checked < SERIES_FIRST_SINCE and not book.get("series")
                           and series_first(book.get("title") or "") is not None)


def _parts(path: str) -> tuple[str, ...]:
    return tuple(x for x in str(path).replace("\\", "/").split("/") if x)


def abs_match(book: dict, items: list[dict], library_dir: str) -> dict | None:
    """The Audiobookshelf item for a library book: the one at the same place in the library folder
    (paths differ across Docker mounts, so it's the part under the library that has to agree), else
    the same ASIN, else the same title and author."""
    if book.get("path"):
        folder = _parts(book["path"])
        if kind_of(book) == "ebook":
            folder = folder[:-1]
        root = _parts(str(Path(library_dir).expanduser()))
        inside = folder[:len(root)] == root and len(folder) > len(root)
        rel = folder[len(root):] if inside else folder
        for item in items:
            theirs = _parts(item.get("rel") or "")
            # Inside the library the whole relative path must agree (less a leading Audiobooks/ or Ebooks/
            # from {kind}, when Audiobookshelf watches that folder); outside it, at least author/title.
            if inside:
                hit = theirs and (theirs == rel or (len(rel) > 2 and rel[0] in ("Audiobooks", "Ebooks")
                                                   and theirs == rel[1:]))
            else:
                hit = len(theirs) >= 2 and rel[-len(theirs):] == theirs
            if hit:
                return item
    if book.get("asin"):
        hit = next((i for i in items if i.get("asin") == book["asin"]), None)
        if hit:
            return hit
    return next((i for i in items if i.get("title") and _titles_match(i["title"], i.get("author", ""),
                                                                  book["title"], book["author"])), None)


def fill_from_audiobookshelf(book: dict, items: list[dict], library_dir: str) -> list[str]:
    """Fill what the book is missing (series, narrators, year, ASIN) from the user's own Audiobookshelf
    library, which often already has it right. Only empty details are filled. Returns what changed."""
    match = abs_match(book, items, library_dir)
    if not match:
        return []
    changes: dict = {}
    if not book.get("series") and match.get("series"):
        changes["series"] = match["series"][:1]
    if not book.get("narrators") and match.get("narrators"):
        changes["narrators"] = match["narrators"][:4]
    if not book.get("released") and match.get("released"):
        changes["released"] = match["released"]
    if not book.get("asin") and re.fullmatch(r"[A-Z0-9]{10}", match.get("asin") or ""):
        changes["asin"] = match["asin"]
    if changes:
        db.update(book["id"], **changes)
    return list(changes)


async def fill_from_audible(book: dict) -> list[str]:
    """Fill only what the book is missing (series, narrators, year, ASIN) from Audible. Returns what changed.
    The one thing it rewrites is a title that leads with its series, once the series fields hold it."""
    db.update(book["id"], details_checked=time.time())
    match = await audible_match(book)
    if not match:
        return []
    changes: dict = {}
    if not book.get("series") and match.get("series"):
        changes["series"] = [{**s, "title": audible.series_name(s["title"])} for s in match["series"][:1]]
    if not book.get("narrators") and match.get("narrators"):
        changes["narrators"] = match["narrators"][:4]
    if not book.get("released") and match.get("released"):
        changes["released"] = match["released"]
    if not book.get("asin") and match.get("asin"):
        changes["asin"] = match["asin"]
    if match.get("series_first") and (book.get("series") or changes.get("series")):
        changes["title"] = match["series_first"]  # the series is in its own fields now, not the title
    if changes:
        db.update(book["id"], **changes)
    return list(changes)


# ---- library helpers ----------------------------------------------------------


def _titles_match(a_title: str, a_author: str, b_title: str, b_author: str) -> bool:
    """Whether two titles by the same author are the same book. "Dune" is "Dune (Unabridged)" and
    "Dune: Deluxe Edition", but "Star Wars: Thrawn" isn't "Star Wars: Thrawn: Alliances"."""
    if normalize(first_author(a_author)) != normalize(first_author(b_author)):
        return False
    a, b = normalize(clean_title(a_title)), normalize(clean_title(b_title))
    return a == b or a == normalize(main_title(b_title)) or normalize(main_title(a_title)) == b


def in_library(asin: str, title: str, author: str, books: list[dict] | None = None,
               kind: str = "audiobook") -> dict | None:
    """The library's copy of a book in one format (any edition, from any source), if it has one."""
    for b in books if books is not None else db.list_books():
        if kind_of(b) == kind and ((asin and b.get("asin") == asin)
                                   or _titles_match(title, author, b["title"], b["author"])):
            return b
    return None


def owned_index(owned: list[dict]) -> tuple[set, dict]:
    """Books from somewhere else (Audiobookshelf), indexed so matching an author's whole list is quick."""
    by_asin = {o["asin"] for o in owned if o.get("asin")}
    by_author: dict[str, list[dict]] = {}
    for o in owned:
        by_author.setdefault(normalize(first_author(o["author"])), []).append(o)
    return by_asin, by_author


def in_owned(b: dict, index: tuple[set, dict]) -> bool:
    by_asin, by_author = index
    if b.get("asin") and b["asin"] in by_asin:
        return True
    return any(_titles_match(b["title"], b["author"], o["title"], o["author"])
               for o in by_author.get(normalize(first_author(b.get("author") or "")), []))


# The same book in its other format shares a folder with it, so this is stricter than in_library:
# two different ASINs are two different editions, which shouldn't share a folder.


def _full_key(b: dict) -> tuple[str, str]:
    return normalize(clean_title(b["title"])), normalize(first_author(b["author"]))


def _main_key(b: dict) -> tuple[str, str]:
    return normalize(main_title(b["title"])), normalize(first_author(b["author"]))


def same_book(a: dict, b: dict) -> bool:
    if a.get("asin") and b.get("asin"):
        return a["asin"] == b["asin"]
    return _titles_match(a["title"], a["author"], b["title"], b["author"])


def companion(book: dict, books: list[dict] | None = None) -> dict | None:
    """The same book in the other format: the ebook of an audiobook, or the other way round."""
    other = "ebook" if kind_of(book) == "audiobook" else "audiobook"
    for b in books if books is not None else db.list_books():
        if kind_of(b) == other and same_book(book, b):
            return b
    return None


def companions(books: list[dict]) -> dict[int, dict]:
    """Every book's other format in the library, by book id (companion() for a whole list at once)."""
    by_asin: dict[tuple, dict] = {}
    by_full: dict[tuple, list[dict]] = {}
    by_main: dict[tuple, list[dict]] = {}
    for b in books:
        if b.get("asin"):
            by_asin.setdefault((kind_of(b), b["asin"]), b)
        by_full.setdefault((kind_of(b), *_full_key(b)), []).append(b)
        by_main.setdefault((kind_of(b), *_main_key(b)), []).append(b)
    found = {}
    for b in books:
        other = "ebook" if kind_of(b) == "audiobook" else "audiobook"
        hit = by_asin.get((other, b["asin"])) if b.get("asin") else None
        if hit is None:
            near = (by_full.get((other, *_full_key(b)), []) + by_main.get((other, *_full_key(b)), [])
                    + by_full.get((other, *_main_key(b)), []))
            hit = next((c for c in near if same_book(b, c)), None)
        if hit:
            found[b["id"]] = hit
    return found


def url_for(url: str, kind: str) -> str:
    """Each format of a catalog book is its own library row, so the ebook's link gets a marker."""
    return url if kind == "audiobook" else f"{url}#ebook"


def add_wanted(b: dict, kind: str = "audiobook", source: str = "audible", status: str = "wanted") -> dict | None:
    """Add a catalog book to Wanted in one format, unless the library already has it in that format."""
    url = url_for(b["url"], kind)
    if in_library(b.get("asin") or "", b["title"], b["author"], kind=kind) or db.get_by_url(url):
        return None
    audio = kind == "audiobook"
    return db.insert({
        "source": source, "source_url": url, "asin": b.get("asin") or "", "title": b["title"], "author": b["author"],
        "narrators": b.get("narrators") or [] if audio else [], "cover_url": b.get("cover_url") or "",
        "description": b.get("description") or "", "language": b.get("language") or "",
        "series": b.get("series") or [], "released": b.get("released") or "", "status": status, "kind": kind,
        # Audible's runtime is the audiobook's; Open Library's page count is the book's.
        "length": b.get("length") or "" if audio == (source == "audible") else "",
    })


HARDCOVER_PER_SYNC = 25  # new shelf books matched per check, so a big first check goes easy on Audible
HARDCOVER_RETRY_DAYS = 30  # a shelf book Audible didn't have is looked up again after this long


async def _hardcover_match(item: dict) -> dict | None:
    """Audible's book for a shelf book. An audio edition's ASIN first, but only if Audible's book has the same
    title and author (Hardcover's data is community-edited, and an ASIN can be another store's or a Kindle
    one); then the exact title and author, the way Fill in missing details matches."""
    if not (item["title"] and item["author"]):
        return None
    if item["asin"]:
        hit = await audible_match({"title": item["title"], "author": item["author"], "asin": item["asin"]})
        if hit and _titles_match(hit.get("title") or "", hit.get("author") or "", item["title"], item["author"]):
            return hit
    return await audible_match({"title": item["title"], "author": item["author"], "asin": ""})


async def sync_hardcover(transport=None, most: int = HARDCOVER_PER_SYNC) -> dict:
    """Books on the connected Hardcover account's Want to Read shelf come to Wanted.

    Each new shelf book is matched on Audible and added in the format chosen in Settings. Each is handled
    once: a book you take off Wanted stays off, and a book Audible doesn't have is listed as not found.
    One check at a time; a second one asked for meanwhile is told so (hardcover.Busy)."""
    from . import hardcover

    lock = hardcover._lock("sync")
    if lock.locked():
        raise hardcover.Busy("Narratarr is already checking your Hardcover shelf.")
    async with lock:
        # Audible adds books all the time: one it didn't have gets another look after a month.
        db.hardcover_forget("not_found", older_than=time.time() - HARDCOVER_RETRY_DAYS * 86400)
        new, more = await hardcover.want_to_read(transport, skip=db.hardcover_seen_ids(), enough=most)
        fmt = config.load().hardcover_format
        kinds = ("audiobook", "ebook") if fmt == "both" else (fmt if fmt in ("audiobook", "ebook") else "audiobook",)
        counts = {"added": 0, "in_library": 0, "not_found": 0}
        added_ids: list[int] = []
        for item in new:
            match = await _hardcover_match(item)
            outcome, book_id = "not_found", None
            if match and match.get("url"):
                outcome = "in_library"
                for kind in kinds:
                    row = add_wanted(match, kind, "audible", "wanted")
                    if row:
                        outcome = "added"
                        added_ids.append(row["id"])
                        book_id = book_id or row["id"]
                    else:
                        have = in_library(match.get("asin") or "", match["title"], match["author"], kind=kind)
                        book_id = book_id or (have or {}).get("id")
            db.hardcover_record(item["id"], item["title"], item["author"], outcome, book_id)
            counts[outcome] += 1
        return {**counts, "checked": len(new), "more": more, "added_ids": added_ids}


def want_other_format(book: dict, status: str = "wanted") -> tuple[dict, bool]:
    """Add the other format of a library book to Wanted. Returns (that row, whether it's new)."""
    kind = "ebook" if kind_of(book) == "audiobook" else "audiobook"
    have = companion(book)
    if have:
        return have, False
    if book["source"] in CATALOGS:
        source, url = book["source"], book["source_url"].split("#")[0]
    elif book.get("asin"):
        source, url = "audible", audible.book_url(book["asin"])
    else:  # a book from a release or your own files: Open Library stands in as its catalog
        source, url = "openlibrary", "https://openlibrary.org/search?" + urlencode(
            {"title": main_title(book["title"]), "author": first_author(book["author"])})
    added = add_wanted({**book, "url": url, "length": book["length"] if kind_of(book) == kind else ""}, kind, source,
                       status)
    if added:
        return added, True
    # Already there: under this link, or as the same book in a form in_library recognises.
    return db.get_by_url(url_for(url, kind)) or in_library(book.get("asin") or "", book["title"], book["author"],
                                                           kind=kind), False


# ---- following ----------------------------------------------------------------


async def _books_for(kind: str, asin: str, name: str = "") -> tuple[str, str, list[dict]]:
    if kind == "author":
        info = await audible.author(asin)
        name = info["name"] or name
        return name, info["image"], await audible.author_books(asin, name)
    title, books = await audible.series_books(asin)
    return title or name, (books[0]["cover_url"] if books else ""), books


async def follow(kind: str, asin: str, name: str = "", add_existing: bool = False) -> tuple[dict, int]:
    """Start following. Upcoming books always go to Wanted; existing ones only if asked."""
    name, image, books = await _books_for(kind, asin, name)
    f = db.add_follow(kind, asin, name, image, [b["asin"] for b in books])
    added = sum(1 for b in books if (add_existing or not _released(b)) and add_wanted(b))
    return f, added


async def refresh(f: dict) -> int:
    """Add any books a followed author or series has gained since we last looked."""
    _, image, books = await _books_for(f["kind"], f["asin"], f["name"])
    known = set(f["known"])
    added = sum(1 for b in books if b["asin"] not in known and add_wanted(b))
    db.update_follow(f["id"], known=sorted(known | {b["asin"] for b in books}), checked_at=time.time(),
                     image=image or f["image"])
    return added


async def refresh_due() -> int:
    added = 0
    for f in db.list_follows():
        if time.time() - (f["checked_at"] or 0) >= FOLLOW_REFRESH_SECONDS:
            try:
                added += await refresh(f)
            except audible.AudibleError as e:
                log.info("Couldn't refresh %s: %s", f["name"], e)
    return added


def follow_counts(f: dict, books: list[dict]) -> dict:
    books = [b for b in books if kind_of(b) == "audiobook"]  # following is for audiobooks
    if f["kind"] == "author":
        name = normalize(f["name"])
        mine = [b for b in books if name in [normalize(a) for a in re.split(r",|&| and ", b["author"] or "")]]
    else:
        mine = [b for b in books if any(s.get("asin") == f["asin"] for s in b.get("series") or [])]
    newest = sorted(mine, key=lambda b: b.get("added_at") or 0, reverse=True)
    return {
        "in_library": sum(b["status"] == "completed" for b in mine),
        "wanted": sum(b["status"] not in ("completed",) for b in mine),
        "downloading": sum(b["status"] in db.ACTIVE for b in mine),
        "requested": sum(b["status"] == "requested" for b in mine),
        # A book of theirs that turned up in the last month, for a "New book" tag.
        "new": any(time.time() - (b.get("added_at") or 0) < 30 * 86400 and b["source"] in CATALOGS for b in mine),
        # Up to three of their covers, newest first, for the series cards.
        "covers": [f"/api/library/{b['id']}/cover" if b.get("path") else b.get("cover_url") or "" for b in newest[:3]],
    }
