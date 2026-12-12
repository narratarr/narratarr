"""Bounded title evidence from listing names; no catalog calls or payload claims.

Partial similarity retrieves candidates. Only a complete normalized title, after
recognized metadata is removed, supports automatic work matching. Unknown text
is retained for review rather than silently treated as an edition or narrator.
"""
from __future__ import annotations

from functools import lru_cache
import re
import unicodedata

from rapidfuzz import fuzz

from . import ebooks, languages

_FORMATS = {"m4b", "mp3", "flac", "aac", "m4a", "ogg", "opus", *map(str.lower, ebooks.FORMATS)}
_META_WORDS = _FORMATS | {"audiobook", "audiobooks", "ebook", "audio", "unabridged", "abridged", "cbr", "vbr", "stereo", "mono", "retail"}
_BARE_WORDS = {"mp3", "m4b", "m4a", "flac", "epub", "pdf", "azw3", "azw", "mobi", "djvu", "cbz", "cbr", "unabridged", "abridged", "vbr"}
_META_PHRASES = re.compile(
    r"\b(?:special edition|(?:\d+(?:st|nd|rd|th) )?anniversary edition|"
    r"full cast|bbc (?:radio )?drama|radio drama|audio drama|dramati[sz](?:ed|ation)|"
    r"graphic ?audio|blinkist|summary|summari[sz]ed)\b")
_QUALIFIER = re.compile(r"\b(?:edition|unabridged|abridged|summary|summari[sz]ed|drama|dramati[sz](?:ed|ation)|full cast)\b")
_TECHNICAL = re.compile(
    r"\b(?:(?:sample rate|sample|bit rate|bitrate) )?\d+(?: \d+)?\s*"
    r"(?:kbps|kbits? s|kbits?|kb s|[km]?hz|gb|mb|kb|bytes?|hours?|hrs?|minutes?|mins?)\b")
_COUNTS = re.compile(r"\b(?:chapter|track|part|disc|cd|p) ?\d+(?: of \d+)?\b|\b\d{1,3}of\d{1,3}\b|\b(?:\d+|xx) (?:of )?(?:\d+|xx)\b")
_BOOK_NUMBER = re.compile(r"\b(?:book|bk|vol|volume) ?\d+\b")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_ARCHIVE = re.compile(r"\b(?:par2|rar|7z)(?: \d+)?\b")
_TRACK = re.compile(r"\b(?:(?:chapter|track|part|disc|cd)\s*)?\d{1,3}(?:\s*(?:of|/)\s*\d{1,3})?(?=\s*\.(?:mp3|m4b|m4a|flac|ogg|aac|opus)\b)", re.I)


def normalize(text: str) -> str:
    """Fold case/diacritics without erasing non-Latin letters."""
    text = unicodedata.normalize("NFKD", str(text or "")).casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"['’]", "", text)
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


@lru_cache(maxsize=256)
def _phrase(text: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(text) + r"(?!\w)")


def _metadata(text: str, names: tuple[str, ...] = (), *, delimited: bool = False) -> str:
    text = normalize(text)
    for name in names:
        if name:
            text = re.sub(r"\b(?:read(?: aloud)? by|narrated by|narrators?|by) " + re.escape(name) + r"(?!\w)", " ", text)
            text = _phrase(name).sub(" ", text)
    text = _TECHNICAL.sub(" ", text)
    text = _META_PHRASES.sub(" ", text)
    text = _COUNTS.sub(" ", text)
    text = _BOOK_NUMBER.sub(" ", text)
    text = _YEAR.sub(" ", text)
    text = _ARCHIVE.sub(" ", text)
    # Bare short numbers are interpreted by the separate series/track guard.
    text = re.sub(r"\b\d{1,3}\b", " ", text)
    return " ".join(word for word in text.split() if word not in (_META_WORDS if delimited else _BARE_WORDS)
                    and not (delimited and languages.name(word) in languages.COMMON))


def _series_names(book: dict) -> tuple[str, ...]:
    names = []
    for series in book.get("series") or []:
        if isinstance(series, dict):
            name = normalize(series.get("title") or "")
            if name:
                short = re.sub(r"^(?:the|a|an) ", "", name)
                names += [name, short, re.sub(r" (?:series|saga|novels?)$", "", short)]
    return tuple(names)


def requested_title(book: dict) -> str:
    """Drop only understood edition/series qualifiers, never arbitrary subtitles."""
    title = str(book.get("title") or "")
    names = _series_names(book)
    original = title
    def qualifier(text):
        normalized = normalize(text)
        return not _metadata(text, names, delimited=True) and (
            _QUALIFIER.search(normalized) or any(_phrase(name).search(normalized) for name in names))
    title = re.sub(r"[\[(]([^\[\]()]+)[\])]", lambda m: " " if qualifier(m[1]) else m[0], title)
    parts = re.split(r"\s*:\s*", title)
    while len(parts) > 1 and qualifier(parts[-1]):
        parts.pop()
    while len(parts) > 1 and normalize(parts[0]) in names:
        parts.pop(0)
    return normalize(":".join(parts)) or normalize(original)


def _author_names(book: dict) -> tuple[str, ...]:
    author = normalize(re.split(r",|&| and ", book.get("author") or "", maxsplit=1)[0])
    words = author.split()
    names = [author]
    if len(words) > 1:
        names.append(" ".join([words[-1], *words[:-1]]))
        if all(len(w) == 1 for w in words[:-1]):
            names.append("".join(words[:-1]) + " " + words[-1])
    return tuple(n for n in names if n)


def _delimited_metadata(raw: str, title: str, names: tuple[str, ...]) -> str:
    def group(match):
        content = normalize(match[1])
        if title and _phrase(title).search(content):
            return match[0]
        return " " if not _metadata(match[1], names, delimited=True) else match[0]
    return re.sub(r"[\[(]([^\[\]()]+)[\])]", group, raw)


def assess(book: dict, item: dict) -> dict:
    title = requested_title(book)
    if item.get("author") and not item.get("release"):
        candidate = requested_title({**book, "title": item.get("title") or ""})
        return _comparison(title, candidate)
    raw = str(item.get("release") or item.get("title") or "")
    narrators = [normalize(n) for n in [*(book.get("narrators") or []), *(item.get("narrators") or [])] if isinstance(n, str) and normalize(n)]
    names = tuple(sorted({*_author_names(book), *_series_names(book), *narrators,
                          " and ".join(narrators), " ".join(narrators)} - {""}, key=len, reverse=True))
    raw = _delimited_metadata(raw, title, names)
    # Subject envelope markers are recognized only at the start, never as title
    # words in the middle or at the end of an otherwise unexplained name.
    raw = re.sub(r"^(?:(?:re|req|as\s*req|tia)\b[\W_]*)+", "", raw, flags=re.I)
    raw = re.sub(r"\.(?:" + "|".join(sorted(_FORMATS, key=len, reverse=True)) + r")(?!\w)", " ", raw, flags=re.I)
    if "audiobook" not in title.split():
        raw = re.sub(r"(?<=[._])audiobook(?=[._])", " ", raw, flags=re.I)
    text = normalize(raw)
    # Protect complete requested-title spans before technical-word cleanup. A book
    # called English, PDF, or 1984 must not vanish as a language/format/year tag.
    parts, pos = [], 0
    spans = list(_phrase(title).finditer(text)) if title else []
    for match in spans:
        before = _metadata(text[pos:match.start()], names)
        if before:
            parts.append(before)
        if not parts or parts[-1] != title:
            parts.append(title)
        pos = match.end()
    after = _metadata(text[pos:], names)
    if after:
        parts.append(after)
    candidate = " ".join(parts)
    return _comparison(title, candidate)


def _comparison(title: str, candidate: str) -> dict:
    if not title or not candidate:
        return {"title": title, "candidate": candidate, "similarity": 0, "exact": False, "review": False}
    exact = title == candidate
    similarity = fuzz.ratio(title, candidate)
    # Retain partial candidates for manual choice, but do not make substring
    # similarity a claim of complete identity. Short titles need word boundaries.
    if len(title) >= 4 or _phrase(title).search(candidate):
        similarity = max(similarity, fuzz.partial_ratio(title, candidate))
    return {"title": title, "candidate": candidate, "similarity": similarity,
            "exact": exact, "review": not exact and similarity >= 70}


def without_track_numbers(raw: str) -> str:
    def replace(match):
        # "Book 2.mp3" still explicitly names a book number.
        if re.search(r"(?:\b(?:book|bk|vol|volume)|#)\s*$", raw[:match.start()], re.I):
            return match[0]
        return " "
    return _TRACK.sub(replace, raw)
