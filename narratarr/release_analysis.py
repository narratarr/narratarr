"""Conservative hints from listing metadata, never a claim about downloaded audio.

Keep title similarity, recording suitability and duplicate evidence separate.
Nothing here fetches details, changes a listing's identity, or discards sources.
"""
from __future__ import annotations

import base64
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlparse

from . import ebooks, release_titles
from .release_titles import normalize

_EBOOK_FORMAT = re.compile(r"\b(?:" + "|".join(sorted(ebooks.FORMATS, key=len, reverse=True)) + r")\b", re.I)
_TECHNICAL_UNIT = re.compile(r"\s*(?:[kmgt]?b(?:its?)?(?:ps|/s)?|[km]?hz)\b", re.I)

# Tags are read outside the book's own title/author, just as languages are.
_RULES = (
    ("adaptation", r"\b(?:(?:bbc[ ._-]+)?radio[ ._-]+drama|bbc[ ._-]+drama|dramati[sz](?:ed|ation)(?:[ ._-]+adaptation)?|audio[ ._-]+drama|graphic[ ._-]*audio)\b", "Adaptation indicated", True),
    ("full_cast", r"\bfull[ ._-]+cast\b", "Full cast indicated", True),
    ("abridged", r"\babridged\b", "Abridged indicated", True),
    ("unabridged", r"\bunabridged\b", "Unabridged indicated", False),
    ("sequel", r"\bsequels?\b", "Sequel content indicated", True),
    ("collection", r"\b(?:omnibus|box[ ._-]*set|collection|books?\s+\d+\s*[-–&]\s*\d+|trilog(?:y|ie))\b", "Collection indicated", True),
    ("partial", r"\b(?:sample(?![ ._-]+rate)|preview|incomplete|missing[ ._-]+(?:part|chapter|track)s?)\b", "Partial content indicated", True),
    ("possible_partial", r"\b(?:cd|disc)\s*\d+\b|\b\d{1,3}\s*of\s*\d{1,3}(?=\.(?:mp3|m4[ab]|flac)\b)", "Numbered part: completeness unknown", False),
    ("archive", r"\.(?:7z(?:\.\d+)?|part\d+\.rar|rar)\b", "Archive in subject", False),
    ("recovery", r"\.par2\b", "Recovery file in subject", False),
    ("special_edition", r"\bspecial[ ._-]+edition\b", "Special edition indicated", False),
    ("summary", r"\b(?:blinkist|summary|summari[sz]ed)\b", "Summary indicated", True),
)


def _without_work(text: str, book: dict) -> str:
    # Preserve edition qualifiers after the work's primary title.
    title = re.split(r"\s*[:(\[]|\s+-\s+", book.get("title") or "", maxsplit=1)[0]
    for value in (title, book.get("author")):
        if value:
            # Preserve phrase boundaries and accept scene-style separators.
            pattern = r"[\W_]+".join(re.escape(w) for w in re.findall(r"\w+", value))
            if pattern:
                text = re.sub(r"(?<!\w)" + pattern + r"(?!\w)", " ", text, flags=re.I)
    return text


def _tags(text: str) -> set[str]:
    tags = {code for code, pattern, _, _ in _RULES if re.search(pattern, text, re.I)}
    # "Sprawl Trilogy 01 - Neuromancer" names one volume, not a trilogy payload.
    if "collection" in tags and re.search(r"\btrilog(?:y|ie)\s+\d+\s*[-.:]", text, re.I):
        without_series = re.sub(r"\btrilog(?:y|ie)\s+\d+\s*[-.:]", "", text, flags=re.I)
        if not re.search(_RULES[5][1], without_series, re.I):
            tags.remove("collection")
    return tags


def _narrators(item: dict, raw: str) -> list[str]:
    names = item.get("narrators") or []
    if isinstance(names, list) and names:
        return [" ".join(n.split()) for n in names if isinstance(n, str) and n.strip()]
    # Never guess from an author field or a bare name. Stop at edition/format delimiters.
    match = re.search(r"\b(?:read(?:\s+aloud)?\s+by|narrated\s+by|narrators?(?:\s*:\s*|\s+))\s*([^\[\]()\n]+)", raw, re.I)
    if not match:
        return []
    credit = " ".join(match[1].split())
    name = re.split(r"\s+by\s+|\s+[-–|]\s+|\b(?:unabridged|abridged|mp3|m4b|m4a|flac|vbr|cbr)\b|\b\d{1,4}(?:\.\d+)?\s*(?:kbps|kbits?/s|kb/s|khz)\b", credit, maxsplit=1, flags=re.I)[0].strip(" ,.;")
    name = re.sub(r"\s+(?:19|20)\d{2}\b.*$", "", name).strip()
    return [n.strip(" ,.;") for n in re.split(r"\s*(?:,|;|&|\band\b)\s*", name, flags=re.I) if n.strip(" ,.;")]



def _series_collection(book: dict, raw: str) -> bool:
    """Only a range attached to a known series name is evidence of a pack."""
    for series in book.get("series") or []:
        if not isinstance(series, dict):
            continue
        words = normalize(series.get("title") or "").split()
        while words and words[0] in {"a", "an", "the"}:
            words.pop(0)
        while words and words[-1] in {"novel", "novels", "series", "saga"}:
            words.pop()
        if not words:
            continue
        name = r"[\W_]+".join(re.escape(w) for w in words)
        pattern = r"(?<!\w)" + name + r"[\W_]+(\d{1,3})\s*[-–]\s*(\d{1,3})\b(?![.\d])"
        for match in re.finditer(pattern, raw, re.I):
            if not _TECHNICAL_UNIT.match(raw[match.end():]) and int(match[2]) > int(match[1]):
                return True
    return False


def analyze(book: dict, item: dict, *, title_evidence: dict | None = None) -> dict:
    raw = item.get("release") or item.get("title") or ""
    result = {"edition": "unknown", "edition_name": "", "requested_edition_match": False,
              "narrators": [], "narrator_evidence": "", "narrator_match": False, "indicators": [], "automatic_ok": True, "reasons": []}
    title_evidence = release_titles.assess(book, item) if title_evidence is None else title_evidence
    if title_evidence["review"]:
        result["indicators"].append({"code": "title_uncertain", "label": "Check the complete title",
                                     "evidence": "Listing title contains unresolved differences from the requested work"})
        result["reasons"].append("Complete title needs review")
    found = _tags(_without_work(raw, book))
    requested = _tags(book.get("title") or "")
    if book.get("kind") == "ebook":
        found &= {"summary"}  # shortened content matters for either book kind
        formats = sorted({fmt.upper() for fmt in _EBOOK_FORMAT.findall(_without_work(raw, book))})
        if len(formats) > 1:
            result["indicators"].append({"code": "format_ambiguity", "label": "Multiple ebook formats named: " + " / ".join(formats),
                                         "evidence": "Release name; the source format is retained and file contents are unverified"})
    else:
        if _series_collection(book, raw):
            found.add("collection")
        if _series_collection(book, book.get("title") or ""):
            requested.add("collection")
        result["narrators"] = _narrators(item, _without_work(raw, {"title": book.get("title")}))
        if result["narrators"]:
            result["narrator_evidence"] = "source" if isinstance(item.get("narrators"), list) and any(
                isinstance(n, str) and n.strip() for n in item["narrators"]) else "name"
        if "special_edition" in found:
            result["edition_name"] = "Special Edition"
            result["requested_edition_match"] = "special_edition" in requested
    for code, _, label, conflicts in _RULES:
        if code not in found:
            continue
        evidence = "Release name"
        result["indicators"].append({"code": code, "label": label, "evidence": evidence})
        if code in ("abridged", "unabridged"):
            result["edition"] = code
        if conflicts and code not in requested:
            result["reasons"].append(label)
    wanted = book.get("narrators") or []
    have = result["narrators"]
    if isinstance(wanted, list) and wanted and have:
        wanted_names = {normalize(n) for n in wanted if isinstance(n, str) and normalize(n)}
        have_names = {normalize(n) for n in have if isinstance(n, str) and normalize(n)}
        result["narrator_match"] = bool(wanted_names and have_names and wanted_names == have_names)
        if wanted_names and have_names and not result["narrator_match"]:
            result["reasons"].append("Different narrator indicated")
            result["indicators"].append({"code": "narrator_conflict", "label": "Different narrator indicated",
                                         "evidence": "Requested narrators compared with " + ("source metadata" if result["narrator_evidence"] == "source" else "release-name credits")})
    result["automatic_ok"] = not result["reasons"]
    return result


def _hash(item: dict) -> str:
    if item.get("protocol") == "usenet":
        return ""
    value = str(item.get("info_hash") or "").strip()
    if not value and str(item.get("url") or "").startswith("magnet:"):
        for xt in parse_qs(urlparse(item["url"]).query).get("xt", []):
            if xt.lower().startswith("urn:btih:"):
                value = xt[9:]
                break
    if re.fullmatch(r"[a-fA-F0-9]{40}", value):
        return value.lower()
    if re.fullmatch(r"[a-zA-Z2-7]{32}", value):
        return base64.b32decode(value.upper()).hex()
    return ""


def annotate_duplicates(items: list[dict]) -> None:
    """Annotate, don't merge: a source may have different routing/availability.

    Rounded sizes only support a *possible* duplicate, together with a strong
    title/author match and the same known format. Hashes prove a shared torrent
    payload, not which narrator/edition that payload contains.
    """
    hashes, fingerprints, subjects = defaultdict(list), defaultdict(list), defaultdict(list)
    for item in items:
        item.pop("duplicate", None)
        item["duplicates"] = []
        if value := _hash(item):
            hashes[value].append(item)
        fmt, size = (item.get("format") or "").upper(), item.get("size") or ""
        if fmt and size and item.get("match", 0) >= 95:
            fingerprints[(fmt, size, item.get("protocol") or "")].append(item)
        if fmt and size and (subject := normalize(item.get("release") or "")):
            subjects[(subject, fmt, size, item.get("protocol") or "")].append(item)
    possible = dict(fingerprints)
    for key, group in subjects.items():
        # These rows already share format, size and protocol. If all have a
        # strong title score, the broader fingerprint group already covers them.
        if len(group) > 1 and not all(i.get("match", 0) >= 95 for i in group):
            possible[key] = group
    for groups, kind in ((hashes, "hash"), (possible, "possible")):
        number = 0
        for group in groups.values():
            if len(group) < 2:
                continue
            # A single shared hash already explains this entire size group.
            if kind == "possible" and len({_hash(i) for i in group}) == 1 and _hash(group[0]):
                continue
            number += 1
            relation = {"kind": kind, "group": f"{kind}-{number}", "count": len(group)}
            for item in group:
                item["duplicates"].append(relation)
                # Retain the strongest single relation for older clients.
                item.setdefault("duplicate", relation)
