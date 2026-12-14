"""Generic release naming regressions; no private corpus names or source URLs."""
import pytest

from narratarr import release_analysis, wanted

BOOK = {"title": "A Quiet Harbor", "author": "Lena Stone", "kind": "audiobook"}


@pytest.mark.parametrize("title", [
    "A Quiet Harbor and Earth", "Beyond A Quiet Harbor", "Exploring A Quiet Harbor",
    "A Quiet Harbor: Winter", "A Quiet Harbor [Companion]", "A Quiet Harbor's Edge",
])
@pytest.mark.parametrize("structured", [False, True])
def test_substring_similarity_does_not_establish_the_complete_work(title, structured):
    item = {"title": title, "author": BOOK["author"]} if structured else {
        "release": f"Lena Stone - {title} [ENG / M4B]"}
    assert wanted.match(BOOK, item) < wanted.AUTO_MATCH


@pytest.mark.parametrize("title", ["A Quiet Harbor", "A Quiet Harbor: Summer"])
def test_requested_subtitle_cannot_be_silently_discarded(title):
    book = {**BOOK, "title": "A Quiet Harbor: Winter"}
    assert wanted.match(book, {"title": title, "author": BOOK["author"]}) < wanted.AUTO_MATCH


@pytest.mark.parametrize("title", ["A Quiet Harbor", "Magnum Opus", "English", "1984", "PDF", "The Sample"])
def test_title_words_are_protected_from_metadata_cleanup(title):
    book = {**BOOK, "title": title}
    assert wanted.match(book, {"release": f"{title} by Lena Stone [ENG / M4B] (2020)"}) == 100


@pytest.mark.parametrize("suffix", ["[MP3]", "[M4B] [128 Kbps]", "(Unabridged) [MP3]", ".m4b"])
def test_normal_release_metadata_does_not_reduce_work_match(suffix):
    assert wanted.match(BOOK, {"release": f"Lena Stone - A Quiet Harbor {suffix}"}) == 100


def test_unknown_bracket_words_remain_title_evidence():
    result = release_analysis.analyze(BOOK, {"release": "A Quiet Harbor [Companion] by Lena Stone"})
    assert "title_uncertain" in {i["code"] for i in result["indicators"]}
    assert not result["automatic_ok"]


@pytest.mark.parametrize("title,author", [
    ("Преступление и наказание", "Фёдор Достоевский"),
    ("雪国", "川端康成"), ("百年孤独", "加西亚 马尔克斯"),
    ("Les Misérables", "Victor Hugo"),
])
def test_unicode_work_and_author_names_are_preserved(title, author):
    book = {"title": title, "author": author}
    assert wanted.match(book, {"title": title, "author": author}) == 100
    assert wanted.match(book, {"release": f"{author} - {title} [MP3]"}) == 100
    assert wanted.match(book, {"title": "An unrelated book", "author": author}) < wanted.AUTO_MATCH


@pytest.mark.parametrize("title", ["", "!!!"])
def test_empty_normalized_titles_never_become_perfect_matches(title):
    assert wanted.match({**BOOK, "title": title}, {"title": title, "author": BOOK["author"]}) == 0


def test_short_title_is_not_matched_inside_an_unrelated_word():
    book = {"title": "It", "author": "Stephen King"}
    assert wanted.match(book, {"release": "Stephen King - Titan [MP3]"}) < wanted.AUTO_MATCH


@pytest.mark.parametrize("suffix", ["[Sample rate 44.1 kHz] [MP3]", "[sample-rate 48000 Hz] [FLAC]"])
def test_sample_rate_is_technical_metadata_not_partial_content(suffix):
    item = {"release": f"A Quiet Harbor by Lena Stone {suffix}"}
    result = release_analysis.analyze(BOOK, item)
    assert "partial" not in {i["code"] for i in result["indicators"]}
    assert result["automatic_ok"]


@pytest.mark.parametrize("suffix,code", [
    ("BBC Drama", "adaptation"), ("Dramatization", "adaptation"),
    ("Dramatisation", "adaptation"), ("Missing Part 16 of 17", "partial"),
])
def test_explicit_content_warnings_are_detected_without_title_specific_rules(suffix, code):
    result = release_analysis.analyze(BOOK, {"release": f"A Quiet Harbor by Lena Stone [{suffix}] [MP3]"})
    assert code in {i["code"] for i in result["indicators"]}
    assert not result["automatic_ok"]


@pytest.mark.parametrize("part", ["07.mp3", "Chapter 07.mp3", "07 of 08.mp3"])
def test_track_filename_numbers_are_not_series_numbers(part):
    book = {**BOOK, "series": [{"title": "Harbor Stories", "sequence": "1"}]}
    item = {"release": f'Lena Stone - "A Quiet Harbor {part}"'}
    assert wanted.match(book, item) == 100
    assert release_analysis.analyze(book, item)["automatic_ok"]


def test_explicit_series_conflict_is_preserved_beside_a_track_name():
    book = {**BOOK, "series": [{"title": "Harbor Stories", "sequence": "1"}]}
    item = {"release": 'Lena Stone - A Quiet Harbor Book 2 - "A Quiet Harbor 07.mp3"'}
    assert wanted.match(book, item) < wanted.AUTO_MATCH


def test_unknown_numbered_prefix_is_not_assumed_to_be_a_series():
    item = {"release": "Lena Stone - Commentary Volume 1 - A Quiet Harbor [MP3]"}
    assert wanted.match(BOOK, item) < wanted.AUTO_MATCH


@pytest.mark.parametrize("title", ["Narrator", "Narrator Bob", "Read by the Sea"])
def test_requested_role_words_are_not_consumed_as_narrator_credits(title):
    book = {**BOOK, "title": title}
    assert wanted.match(book, {"release": f"{title} by Lena Stone [MP3]"}) == 100


def test_numeric_subtitle_is_part_of_the_work_identity():
    book = {**BOOK, "title": "A Quiet Harbor: 1984"}
    assert wanted.match(book, {"title": "A Quiet Harbor", "author": BOOK["author"]}) < wanted.AUTO_MATCH


def test_unrecognised_subtitle_words_do_not_become_technical_metadata():
    item = {"title": "A Quiet Harbor: English", "author": BOOK["author"]}
    assert wanted.match(BOOK, item) < wanted.AUTO_MATCH


@pytest.mark.parametrize("word", ["Opus", "English", "Audio"])
def test_bare_words_are_not_automatically_format_or_language_tags(word):
    book = {**BOOK, "title": "Magnum"}
    assert wanted.match(book, {"release": f"Lena Stone - Magnum {word}"}) < wanted.AUTO_MATCH


def test_distinct_unicode_narrator_names_do_not_match_as_empty_strings():
    book = {**BOOK, "narrators": ["张三"]}
    result = release_analysis.analyze(book, {"release": "A Quiet Harbor by Lena Stone", "narrators": ["李四"]})
    assert not result["narrator_match"]
    assert not result["automatic_ok"]


@pytest.mark.parametrize("numbers", ["Book 1 Book 2", "#1 #2"])
def test_agreeing_number_cannot_hide_a_conflicting_series_number(numbers):
    book = {**BOOK, "series": [{"title": "Harbor Stories", "sequence": "1"}]}
    assert wanted.match(book, {"release": f"Lena Stone - A Quiet Harbor {numbers} [M4B]"}) < wanted.AUTO_MATCH


def test_empty_normalized_narrator_values_remain_unknown():
    result = release_analysis.analyze({**BOOK, "narrators": ["???"]},
                                     {"release": "A Quiet Harbor by Lena Stone", "narrators": ["!!!"]})
    assert not result["narrator_match"]
    assert result["automatic_ok"]


def test_exact_repeated_subjects_can_have_possible_duplicate_evidence_below_auto_threshold():
    rows = [{"url": str(n), "release": "Lena Stone - Harbor Stories 01 - A Quiet Harbor",
             "format": "MP3", "size": "400 MB", "protocol": "usenet", "match": 84} for n in range(2)]
    rows.append({**rows[0], "url": "other", "release": "A Different Novel by Lena Stone"})
    release_analysis.annotate_duplicates(rows)
    assert rows[0]["duplicate"]["kind"] == "possible"
    assert rows[0]["duplicate"] == rows[1]["duplicate"]
    assert not rows[2].get("duplicate")


@pytest.mark.parametrize("word", ["1984", "Opus", "English"])
def test_bracketed_catalog_title_words_are_preserved(word):
    book = {**BOOK, "title": f"A Quiet Harbor ({word})"}
    assert wanted.match(book, {"title": "A Quiet Harbor", "author": BOOK["author"]}) < wanted.AUTO_MATCH


@pytest.mark.parametrize("spacing", [" ", " " * 5000])
def test_narrator_credit_whitespace_is_canonical(spacing):
    book = {**BOOK, "narrators": ["Reader Surname"]}
    result = release_analysis.analyze(book, {"release": f"A Quiet Harbor narrated by Reader{spacing}Surname [MP3]"})
    assert result["narrators"] == ["Reader Surname"]
    assert result["narrator_match"]


@pytest.mark.parametrize("structured,expected", [(False, "name"), (True, "source")])
def test_narrator_hints_retain_their_provenance(structured, expected):
    item = {"release": "A Quiet Harbor read by Lena Stone [MP3]"}
    if structured:
        item["narrators"] = ["Lena Stone"]
    result = release_analysis.analyze(BOOK, item)
    assert result["narrator_evidence"] == expected


@pytest.mark.parametrize("word", ["1984", "Opus", "English"])
def test_identical_canonical_bracket_text_is_a_positive_match(word):
    book = {**BOOK, "title": f"A Quiet Harbor ({word})"}
    assert wanted.match(book, {"release": f"Lena Stone - A Quiet Harbor ({word}) [M4B]"}) == 100


def test_intrinsic_re_prefix_survives_subject_envelope_cleanup():
    book = {**BOOK, "title": "Re: The Harbor"}
    for prefix in ("", "REQ: "):
        assert wanted.match(book, {"release": f"{prefix}Re: The Harbor by Lena Stone [EPUB]"}) == 100


@pytest.mark.parametrize("credits", ["Jo North, Lena Stone", "Lena Stone, Jo North", "Lena M. Stone"])
def test_explicit_author_credit_lists_are_not_extra_title_words(credits):
    book = {**BOOK, "author": "Lena Stone, Jo North"}
    assert wanted.match(book, {"release": f"A Quiet Harbor by {credits} [MP3]"}) == 100


@pytest.mark.parametrize("tags", ["[ENG / DOC PDF]", "(Unabr - FLAC [2020])", "[MP3 Subtitles]", "(illus) (EPUB)"])
def test_delimited_document_and_recording_metadata_does_not_change_identity(tags):
    assert wanted.match(BOOK, {"release": f"Lena Stone - A Quiet Harbor {tags}"}) == 100


def test_unknown_text_after_an_author_is_still_reviewed():
    assert wanted.match(BOOK, {"release": "A Quiet Harbor by Lena Stone Companion"}) < wanted.AUTO_MATCH


@pytest.mark.parametrize("credit", ["Lena Stone and Commentary", "Lena Stone and Critical Commentary",
                                    "Lena Stone, An Analysis", "Lena Critical Commentary Stone", "Lena Stone and Jo North"])
def test_unknown_credit_words_are_not_assumed_to_be_catalog_coauthors(credit):
    item = {"release": f"A Quiet Harbor by {credit} [MP3]"}
    assert wanted.match(BOOK, item) < wanted.AUTO_MATCH
