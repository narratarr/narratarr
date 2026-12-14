"""Manual inspection order must not weaken automatic selection or hide sources."""
from copy import deepcopy

import pytest

from narratarr import release_analysis, release_titles, wanted

BOOK = {"title": "A Quiet Harbor", "author": "Lena Stone", "kind": "audiobook", "narrators": ["Reader Surname"]}


def row(raw, *, book=BOOK, **fields):
    result = {"url": raw, "release": raw, "title": raw, "format": "M4B", "protocol": "torrent",
              "seeders": 10, "usable": True, "language_ok": True, **fields}
    evidence = release_titles.assess(book, result)
    result["match"] = wanted.match(book, result, title_evidence=evidence)
    result["release_analysis"] = release_analysis.analyze(book, result, title_evidence=evidence)
    return result


def recommend(book, items):
    from narratarr.release_ranking import recommend
    return recommend(book, items)


@pytest.mark.parametrize("name", ["A Quiet Harbor (Chaptered) [Reader Surname] - Lena Stone [M4B]",
                                'Lena Stone - A Quiet Harbor (2020) [Reader Surname] [Chaptered].mp3'])
def test_narrator_name_lead_precedes_unknown_recording_but_stays_manual(name):
    generic = row("A Quiet Harbor by Lena Stone [M4B]", seeders=100)
    lead = row(name)
    items = [generic, lead]
    before = deepcopy(items)
    assert [r["url"] for r in recommend(BOOK, items)] == [lead["url"], generic["url"]]
    assert items == before
    assert wanted.best(items)["url"] == generic["url"]
    assert lead["match"] < wanted.AUTO_MATCH
    assert not lead["release_analysis"]["automatic_ok"]


@pytest.mark.parametrize("name,fields", [
    ("A Quiet Harbor and Earth, 2020 North Press (Reader Surname) - Lena Stone [M4B]", {}),
    ("Commentary on A Quiet Harbor, 2020 (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor: A Different Story, 2020 (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor, 2020 (Reader Surname) - Lena Stone [Summary] [M4B]", {}),
    ("A Quiet Harbor, 2020 (Reader Surname) - Lena Stone [Radio Drama] [M4B]", {}),
    ("A Quiet Harbor Book 2, 2020 (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor", {"author": "Other Author", "narrators": ["Reader Surname"]}),
    ("A Quiet Harbor, 2020 (Reader Surname) - Lena Stone [M4B]", {"narrators": ["Other Reader"]}),
    ("A Quiet Harbor, 2020: A Different Story (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor, 2020 Commentary (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor (2020) Study Guide (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor (2020): A Critical Companion (Reader Surname) - Lena Stone [M4B]", {}),
    ("A Quiet Harbor, 2020 Not Reader Surname - Lena Stone [M4B]", {}),
    ("A Quiet Harbor, 2020 North Press (Reader Surname) - Lena Stone [M4B]", {}),
])
def test_name_mentions_do_not_promote_different_or_conflicting_candidates(name, fields):
    generic = row("A Quiet Harbor by Lena Stone [M4B]")
    conflict = row(name, **fields)
    assert recommend(BOOK, [conflict, generic])[0]["url"] == generic["url"]


@pytest.mark.parametrize("book,raw", [
    ({**BOOK, "narrators": ["Lena Stone"]}, "A Quiet Harbor by Lena Stone [M4B]"),
    ({**BOOK, "title": "Reader Surname"}, "Reader Surname by Lena Stone [M4B]"),
])
def test_author_and_title_words_do_not_create_narrator_name_evidence(book, raw):
    result = recommend(book, [row(raw, book=book)])[0]
    assert "narrator not listed" in result["recommendation"]["reason"]
    assert "appears" not in result["recommendation"]["reason"]


@pytest.mark.parametrize("state", [{"failed": "Earlier failure"}, {"turned_down": True}, {"seeders": 0},
                                   {"usable": False}, {"language_ok": False}])
def test_unavailable_or_avoided_narrator_lead_stays_below_fresh_usable_choice(state):
    generic = row("A Quiet Harbor by Lena Stone [M4B]")
    lead = row("A Quiet Harbor (Chaptered) [Reader Surname] - Lena Stone [M4B]", **state)
    ranked = recommend(BOOK, [lead, generic])
    assert ranked[0]["url"] == generic["url"]
    assert len(ranked) == 2


def test_recommendation_keeps_source_identity_and_stable_ties():
    items = [row("A Quiet Harbor by Lena Stone [M4B]", url=str(i), indexer="Source") for i in range(3)]
    assert [r["url"] for r in recommend(BOOK, items)] == ["0", "1", "2"]
    assert all(r["indexer"] == "Source" for r in recommend(BOOK, items))


def test_explicit_recording_credit_and_requested_edition_get_honest_reasons():
    book = {**BOOK, "title": "A Quiet Harbor: Special Edition"}
    item = row("A Quiet Harbor: Special Edition by Lena Stone [M4B]", book=book)
    assert recommend(book, [item])[0]["recommendation"]["reason"] == "Special Edition named; narrator not listed"
    source = row("A Quiet Harbor by Lena Stone [M4B]", narrators=["Reader Surname"])
    assert recommend(BOOK, [source])[0]["recommendation"]["reason"] == "Source lists requested narrator"


def test_ebook_recommendations_do_not_claim_audiobook_narrator_preferences():
    book = {**BOOK, "kind": "ebook"}
    item = row("A Quiet Harbor by Lena Stone [EPUB]", book=book, format="EPUB")
    assert recommend(book, [item])[0]["recommendation"]["reason"] == "Title matches; EPUB preferred"


@pytest.mark.parametrize("narrators", [None, "Reader Surname", [], [None, "", "!!!"]])
def test_missing_or_invalid_requested_narrators_do_not_create_name_leads(narrators):
    book = {**BOOK, "narrators": narrators}
    item = row("A Quiet Harbor by Lena Stone [M4B]")
    result = recommend(book, [item])[0]
    assert "Requested narrator" not in result["recommendation"]["reason"]


def test_fresh_subtitle_review_precedes_failed_exact_title_but_explicit_conflicts_do_not():
    failed = row("A Quiet Harbor by Lena Stone [M4B]", failed="Earlier failure")
    fresh = row("A Quiet Harbor: The Lives of Sailors by Lena Stone [M4B]")
    summary = row("A Quiet Harbor by Lena Stone [Summary] [M4B]")
    assert fresh["match"] == 84
    assert [r["url"] for r in recommend(BOOK, [failed, fresh, summary])] == [fresh["url"], failed["url"], summary["url"]]


@pytest.mark.parametrize("state", [{"failed": "Earlier failure"}, {"turned_down": True}])
def test_disabled_retry_explains_the_missing_client(state):
    item = row("A Quiet Harbor by Lena Stone [M4B]", usable=False, **state)
    assert recommend(BOOK, [item])[0]["recommendation"]["reason"] == "No configured download client"
