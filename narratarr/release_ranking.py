"""Manual inspection order. Never change matching, eligibility or worker choices."""
from __future__ import annotations

import re

from . import release_titles


def _remove(text: str, phrase: str) -> str:
    return re.sub(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", " ", text) if phrase else text


def _dated_title(book: dict, item: dict, title: str, text: str) -> bool:
    """An exact title followed by a year is a metadata lead, not proven identity.

    Unknown publisher/credit words stay unresolved. Do not promote an extended
    title or commentary just because the requested title occurs inside it.
    """
    evidence = release_titles.assess(book, item)
    if not title or not (" " + evidence["candidate"] + " ").startswith(" " + title + " "):
        return False
    match = re.search(r"(?<!\w)" + re.escape(title) + r"(?!\w)", text)
    return bool(match and re.match(r"\s+(?:19|20)\d{2}(?:\s|$)", text[match.end():]))


def recommend(book: dict, items: list[dict]) -> list[dict]:
    """Copy and order picker rows; retain every original source and all safeguards."""
    ebook = book.get("kind") == "ebook"
    favorite = "EPUB" if ebook else "M4B"
    title = release_titles.requested_title(book)
    wanted_names = [release_titles.normalize(n) for n in book.get("narrators", [])
                    if isinstance(n, str) and release_titles.normalize(n)] if not ebook else []
    own_words = (title, release_titles.normalize(book.get("title")), *release_titles._author_names(book))
    ranked = []
    for item in items:
        analysis = item.get("release_analysis") or {}
        codes = {hint["code"] for hint in analysis.get("indicators", [])}
        reasons = analysis.get("reasons", [])
        conflict = any(reason != "Complete title needs review" for reason in reasons)
        score = item.get("match", 0)
        text = release_titles.normalize(item.get("release") or item.get("title") or "")
        outside_work = text
        for phrase in own_words:
            outside_work = _remove(outside_work, phrase)
        mention = any(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", outside_work) for name in wanted_names)
        plausible = score >= 84 and not conflict and (
            "title_uncertain" not in codes or (mention and _dated_title(book, item, title, text)))
        narrator = bool(analysis.get("narrator_match")) and not ebook
        edition = bool(analysis.get("requested_edition_match")) and not ebook
        lead = plausible and mention
        recording = (2 if narrator and plausible else int(lead)) + int(edition and plausible)
        seeds = item.get("seeders")
        alive = seeds is None or seeds > 0
        avoided = bool(item.get("failed") or item.get("turned_down"))
        key = (bool(item.get("usable")), item.get("language_ok", True), alive, plausible, not avoided,
               recording, analysis.get("automatic_ok", True), score >= 95, score,
               item.get("source") in ("librivox", "oldtimeradio"),
               (item.get("format") or "").upper() == favorite, seeds if seeds is not None else 50)

        if item.get("failed"):
            reason = "Failed before; available for manual retry"
        elif item.get("turned_down"):
            reason = "Previously turned down; available for manual selection"
        elif not item.get("usable"):
            reason = "No configured download client"
        elif item.get("language_ok") is False:
            reason = "Outside your preferred languages"
        elif not alive:
            reason = "No seeders reported"
        elif conflict:
            reason = next(reason for reason in reasons if reason != "Complete title needs review")
        else:
            if narrator and plausible:
                reason = "Source lists requested narrator" if analysis.get("narrator_evidence") == "source" else "Name credits requested narrator"
            elif lead:
                reason = "Requested narrator name appears"
            elif edition and plausible:
                reason = "Special Edition named"
            elif "title_uncertain" in codes or score < 84:
                reason = "Complete title needs review"
            else:
                reason = "Title matches"
            if "title_uncertain" in codes and plausible:
                reason += "; title needs review"
            elif wanted_names and not analysis.get("narrators") and not lead:
                reason += "; narrator not listed"
            elif ebook and (item.get("format") or "").upper() == favorite and plausible:
                reason += "; EPUB preferred"
        ranked.append((key, {**item, "recommendation": {"reason": reason}}))
    return [item for _, item in sorted(ranked, key=lambda pair: pair[0], reverse=True)]
