"""Recording suitability is separate from a title match; no media or real indexers."""
import pytest
from fastapi.testclient import TestClient

from narratarr import api, config, db, wanted
from narratarr.sources.base import Details, Page

BOOK = {"title": "Neuromancer", "author": "William Gibson", "kind": "audiobook"}


def analyze(release, book=None, **fields):
    from narratarr.release_analysis import analyze
    return analyze(book or BOOK, {"title": release, "release": release, **fields})


def codes(result):
    return {i["code"] for i in result["indicators"]}


def test_missing_edition_is_unknown_and_not_a_penalty():
    result = analyze("Neuromancer by William Gibson [M4B]")
    assert result["edition"] == "unknown"
    assert result["automatic_ok"] is True
    assert result["narrators"] == []


@pytest.mark.parametrize("suffix,code", [
    ("BBC Radio Drama", "adaptation"), ("Dramatized Adaptation", "adaptation"),
    ("Full Cast", "full_cast"), ("Abridged", "abridged"),
    ("Sequels - Count Zero", "sequel"), ("Trilogie", "collection"),
    ("Books 1-3", "collection"), ("Sample", "partial"),
])
def test_explicit_conflicts_require_a_person(suffix, code):
    result = analyze(f"William Gibson - Neuromancer [{suffix}]")
    assert code in codes(result)
    assert result["automatic_ok"] is False
    assert result["reasons"]


@pytest.mark.parametrize("name,code", [
    ('[01/14] "William.Gibson.Neuromancer.1984.Audiobook.7z.001"', "archive"),
    ('(01/16) "William Gibson - Neuromancer 1 - Neuromancer.par2"', "recovery"),
    ("William Gibson - Neuromancer CD1 (2003) MP3", "possible_partial"),
])
def test_subject_warnings_do_not_claim_a_bad_payload(name, code):
    result = analyze(name)
    assert code in codes(result)
    assert result["automatic_ok"] is True


def test_numbered_book_in_a_series_is_not_a_collection():
    result = analyze('William Gibson - Sprawl Trilogy 01 - Neuromancer (2021) [MP3]',
                     book={**BOOK, "series": [{"title": "Sprawl Trilogy", "sequence": "1"}]})
    assert "collection" not in codes(result)
    assert result["automatic_ok"] is True


@pytest.mark.parametrize("title", ["The Sample", "Radio Drama", "The Collection", "Abridged"])
def test_book_title_words_do_not_become_release_tags(title):
    result = analyze(f"{title} - William Gibson [MP3]", book={**BOOK, "title": title})
    assert result["automatic_ok"] is True


def test_requested_adaptation_is_allowed_and_unabridged_is_not_abridged():
    result = analyze("Neuromancer - William Gibson BBC Radio Drama", book={**BOOK, "title": "Neuromancer: BBC Radio Drama"})
    assert result["automatic_ok"] is True
    result = analyze("Neuromancer - William Gibson [Unabridged]")
    assert result["edition"] == "unabridged"
    assert "abridged" not in codes(result)


def test_narrator_is_only_extracted_from_explicit_evidence():
    result = analyze("Neuromancer read by William Gibson - William Gibson [MP3]")
    assert result["narrators"] == ["William Gibson"]
    assert analyze("Neuromancer - William Gibson")['narrators'] == []
    assert analyze("Neuromancer [MP3]", narrators=["Robertson Dean"])["narrators"] == ["Robertson Dean"]


def test_known_narrator_conflict_is_manual_but_unknown_is_not_penalized():
    book = {**BOOK, "narrators": ["Robertson Dean"]}
    assert analyze("Neuromancer read by William Gibson [MP3]", book=book)["automatic_ok"] is False
    assert analyze("Neuromancer [MP3]", book=book)["automatic_ok"] is True
    assert analyze("Neuromancer [MP3]", book=book, narrators=["Robertson Dean"])["automatic_ok"] is True


def test_ebook_titles_do_not_get_audio_edition_rules():
    assert analyze("Neuromancer [Abridged]", book={**BOOK, "kind": "ebook"})["automatic_ok"] is True


def test_duplicate_annotations_never_remove_sources_or_confirm_by_size():
    from narratarr.release_analysis import annotate_duplicates
    rows = [dict(url=str(i), title="Neuromancer", release="Neuromancer by William Gibson", format="MP3", size="580.3 MB", match=100) for i in range(5)]
    rows[0]["info_hash"] = "a" * 40
    rows[1]["info_hash"] = "A" * 40
    rows[2]["info_hash"] = "invalid"
    rows[3]["release"] = "Different Book"
    rows[3]["match"] = 70
    rows[4]["format"] = "FLAC"
    annotate_duplicates(rows)
    assert len(rows) == 5
    assert rows[0]["duplicate"] == rows[1]["duplicate"]
    assert rows[0]["duplicate"]["kind"] == "hash"
    assert rows[2]["duplicate"]["kind"] == "possible"
    assert not rows[3].get("duplicate") and not rows[4].get("duplicate")
    assert [r["url"] for r in rows] == list(map(str, range(5)))


def test_blank_hashes_sizes_and_different_protocols_do_not_confirm_duplicates():
    from narratarr.release_analysis import annotate_duplicates
    rows = [dict(title="Neuromancer", format="MP3", size="", match=100, info_hash="x", protocol=p) for p in ("torrent", "usenet")]
    annotate_duplicates(rows)
    assert all(not row.get("duplicate") for row in rows)


@pytest.fixture
def releases(monkeypatch):
    config.update({"prowlarr_url": "http://indexer", "prowlarr_api_key": "test", "qbittorrent_url": "http://client"})
    rows = []
    class Indexer:
        async def search(self, query):
            return Page(items=rows, page=1, total_pages=1)
        async def find(self, title, author):
            return Page(items=[], page=1, total_pages=1)
    monkeypatch.setattr(wanted, "get_source", lambda name: Indexer())
    return rows


async def test_find_releases_ranks_conflicts_below_unknown_and_best_never_picks_them(releases):
    releases.extend([
        Details(url="drama", title="Neuromancer", release="Neuromancer - William Gibson BBC Radio Drama", format="M4B", protocol="torrent", seeders=900),
        Details(url="plain", title="Neuromancer", release="Neuromancer - William Gibson", format="MP3", protocol="torrent", seeders=1),
    ])
    found = await wanted.find_releases(BOOK)
    assert found[0]["url"] == "plain"
    assert found[1]["match"] == 100  # honest title score, distinct from recording suitability
    assert found[1]["release_analysis"]["automatic_ok"] is False
    assert wanted.best(found)["url"] == "plain"
    assert wanted.best(found[1:]) is None


async def test_best_uses_real_title_score_before_format_and_seeders(releases):
    rows = [{"url": "weak", "match": 86, "usable": True, "format": "M4B", "seeders": 100},
            {"url": "strong", "match": 94, "usable": True, "format": "MP3", "seeders": 1}]
    rows.sort(key=wanted._preference, reverse=True)
    assert rows[0]["url"] == "strong"


async def test_picker_surfaces_requested_narrator_lead_without_changing_automatic_pick(releases):
    book_data = {"title": "A Quiet Harbor", "author": "Lena Stone", "kind": "audiobook",
                 "narrators": ["Reader Surname"]}
    releases.extend([
        Details(url="generic", title="A Quiet Harbor", release="A Quiet Harbor by Lena Stone [M4B]",
                format="M4B", protocol="torrent", seeders=100),
        Details(url="lead", title="A Quiet Harbor", format="M4B", protocol="torrent", seeders=10,
                release="A Quiet Harbor (2020) [Reader Surname] [Chaptered] - Lena Stone [M4B]"),
    ])
    book = db.insert({**book_data, "source": "audible", "source_url": "https://example.org/book", "status": "wanted"})
    rows = (await api.releases(book["id"]))["items"]
    assert [r["url"] for r in rows] == ["lead", "generic"]
    assert rows[0]["match"] < wanted.AUTO_MATCH
    assert rows[0]["release_analysis"]["automatic_ok"] is False
    assert rows[0]["recommendation"]["reason"] == "Requested narrator name appears; title needs review"
    assert rows[1]["recommendation"]["reason"] == "Title matches; narrator not listed"
    automatic = await wanted.find_releases(book)
    assert automatic[0]["url"] == "generic"
    assert wanted.best(automatic)["url"] == "generic"


async def test_picker_keeps_avoided_releases_for_retry_below_fresh_choices(releases):
    releases.extend(Details(url=url, title="Neuromancer", author="William Gibson", format="M4B",
                            protocol="torrent", seeders=100-index) for index, url in enumerate(("failed", "declined", "fresh")))
    book = db.insert({**BOOK, "source": "audible", "source_url": "https://example.org/book", "status": "wanted",
                      "failed_releases": [{"url": "failed", "error": "Earlier transfer failed"}],
                      "skipped_releases": ["declined"]})
    rows = (await api.releases(book["id"]))["items"]
    assert [r["url"] for r in rows] == ["fresh", "failed", "declined"]
    assert rows[1]["failed"] == "Earlier transfer failed"
    assert rows[2]["turned_down"] is True
    assert "retry" in rows[1]["recommendation"]["reason"]


@pytest.mark.parametrize("structured", [False, True])
async def test_uncertain_subtitle_variants_remain_manual_candidates(releases, structured):
    book = {"title": "A Quiet Harbor: Ships and Trade Across the Northern Coast",
            "author": "Lena Stone", "kind": "audiobook"}
    title = "A Quiet Harbor: The Forgotten Lives of Sailors and Their Families"
    releases.append(Details(url="manual-variant", title=title,
                            release="" if structured else f"Lena Stone - {title} [M4B]",
                            author="Lena Stone" if structured else "", format="M4B", protocol="torrent"))
    releases.append(Details(url="unrelated", title="Gardening With Roses", author="Other Author",
                            format="M4B", protocol="torrent"))
    found = await wanted.find_releases(book)
    assert [row["url"] for row in found] == ["manual-variant"]
    assert 60 <= found[0]["match"] < wanted.AUTO_MATCH
    assert found[0]["release_analysis"]["automatic_ok"] is False
    assert "title_uncertain" in codes(found[0]["release_analysis"])
    assert wanted.best(found) is None


def test_api_filters_can_reach_results_after_sixty(releases):
    releases.extend(Details(url=f"https://example.org/{i}", title="Neuromancer", release="Neuromancer - William Gibson", format="MP3", protocol="torrent") for i in range(65))
    releases.append(Details(url="https://example.org/m4b", title="Neuromancer", release="Neuromancer - William Gibson", format="M4B", protocol="torrent", seeders=0))
    book = db.insert({**BOOK, "source": "audible", "source_url": "https://example.org/book", "status": "wanted"})
    with TestClient(api.app) as client:
        response = client.get(f"/api/library/{book['id']}/releases")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 66
    assert any(r["format"] == "M4B" for r in response.json()["items"])


async def test_complete_user_example_keeps_all_forty_choices(releases):
    import json
    import re
    from pathlib import Path
    from narratarr.sources.prowlarr import tidy_title
    rows = json.loads((Path(__file__).parent / 'fixtures/neuromancer_releases.json').read_text())
    for i, row in enumerate(rows):
        fmt = re.search(r'\b(M4B|MP3|FLAC)\b', row['release'], re.I)
        releases.append(Details(url=f'https://example.org/release/{i}', title=tidy_title(row['release']),
                                protocol='usenet' if row['indexer']=='DS' else 'torrent',
                                format=fmt[0].upper() if fmt else '', **row))
    found = await wanted.find_releases(BOOK)
    assert len(found) == 40
    for row in found:
        if any(word in row['release'].lower() for word in ('radio drama','sequels','trilogie')):
            assert not row['release_analysis']['automatic_ok']
    assert any(row.get('duplicate', {}).get('kind') == 'possible' for row in found)
    assert wanted.best(found)['format'] == 'M4B'


async def test_conflict_only_search_explains_recording_review_instead_of_client_failure(releases):
    releases.append(Details(url='drama', title='Neuromancer', release='Neuromancer - William Gibson BBC Radio Drama', protocol='torrent', seeders=10))
    book = db.insert({**BOOK, 'source':'audible', 'source_url':'https://example.org/book', 'status':'wanted'})
    assert await wanted.search_and_grab(book) is None
    assert 'recording' in db.get(book['id'])['search_note'].lower()
    assert 'download clients' not in db.get(book['id'])['search_note'].lower()


def test_base32_and_hex_magnets_confirm_only_the_same_torrent_payload():
    import base64
    from narratarr.release_analysis import annotate_duplicates
    h = 'ab' * 20
    b32 = base64.b32encode(bytes.fromhex(h)).decode()
    rows = [dict(protocol='torrent', url=f'magnet:?xt=urn:btih:{b32}'), dict(protocol='torrent',info_hash=h)]
    annotate_duplicates(rows)
    assert rows[0]['duplicate']['kind'] == rows[1]['duplicate']['kind'] == 'hash'


def test_matching_work_words_do_not_trigger_cross_protocol_size_deduplication():
    from narratarr.release_analysis import annotate_duplicates
    rows = [dict(title='Neuromancer', format='MP3', size='500 MB', match=100,protocol=p) for p in ('torrent','usenet')]
    annotate_duplicates(rows)
    assert all(not row.get('duplicate') for row in rows)


@pytest.mark.parametrize('credit,names', [
    ('Robertson Dean and John Smith', ['Robertson Dean', 'John Smith']),
    ('Robertson Dean, John Smith', ['Robertson Dean', 'John Smith']),
    ('Robertson Dean & John Smith', ['Robertson Dean', 'John Smith']),
    ('Robertson Dean; John Smith', ['Robertson Dean', 'John Smith']),
    ('Robertson Dean 2011', ['Robertson Dean']),
])
def test_narrator_credit_lists_and_years_do_not_invent_conflicts(credit, names):
    result = analyze(f'Neuromancer - William Gibson read by {credit} [MP3]', book={**BOOK, 'narrators': names})
    assert result['narrators'] == names
    assert result['automatic_ok'] is True


def test_graphicaudio_brand_requires_recording_review():
    result = analyze('Neuromancer - William Gibson [GraphicAudio]')
    assert 'adaptation' in codes(result)
    assert not result['automatic_ok']


def test_overlapping_duplicate_evidence_remains_traceable_on_every_member():
    from narratarr.release_analysis import annotate_duplicates
    rows = [dict(url=str(i),title='Neuromancer',format='MP3',size='500 MB',match=100,info_hash=('a' if i<2 else 'b')*40) for i in range(3)]
    annotate_duplicates(rows)
    assert {d['kind'] for d in rows[0]['duplicates']} == {'hash','possible'}
    for row in rows:
        for relation in row['duplicates']:
            members = [r for r in rows if relation in r['duplicates']]
            assert len(members) == relation['count'] >= 2
    previous = [dict(r) for r in rows]
    annotate_duplicates(rows)
    assert rows == previous


def test_shared_hash_alone_does_not_need_redundant_size_warning():
    from narratarr.release_analysis import annotate_duplicates
    rows = [dict(url=str(i),format='MP3',size='500 MB',match=100,info_hash='a'*40) for i in range(2)]
    annotate_duplicates(rows)
    assert all([d['kind'] for d in r['duplicates']] == ['hash'] for r in rows)


async def test_large_search_yields_to_other_requests_during_matching(releases, monkeypatch):
    import asyncio
    from narratarr import release_analysis
    releases.extend(Details(url=str(i),title='Neuromancer',author='William Gibson',release='Neuromancer - William Gibson',protocol='torrent') for i in range(200))
    original = release_analysis.analyze
    observed = []
    ticks = []
    def inspect(book, item, **kwargs):
        if not observed:
            asyncio.get_running_loop().call_soon(lambda: ticks.append(True))
        observed.append(bool(ticks))
        return original(book, item, **kwargs)
    monkeypatch.setattr(release_analysis, 'analyze', inspect)
    assert len(await wanted.find_releases(BOOK)) == 200
    assert observed[0] is False
    assert observed[-1] is True


def test_picker_payload_omits_unused_download_details(releases):
    releases.append(Details(url='https://example.org/release',title='Neuromancer',author='William Gibson',release='Neuromancer - William Gibson',
                            protocol='torrent',format='M4B',description='unused'*1000,files=[{'url':'https://example.org/audio.mp3','size':1}]*1000))
    book=db.insert({**BOOK,'source':'audible','source_url':'https://example.org/book','status':'wanted'})
    with TestClient(api.app) as client:
        result=client.get(f"/api/library/{book['id']}/releases")
    assert result.status_code==200
    row=result.json()['items'][0]
    assert row['url']=='https://example.org/release' and row['match']==100
    assert not {'files','description','cover_url','download_url','trackers'} & row.keys()


BLACK_ECHO = {'title':'The Black Echo: Special Edition','author':'Michael Connelly','kind':'audiobook',
              'narrators':['Titus Welliver'],'series':[{'title':'A Harry Bosch Novel','sequence':'1'}]}


async def test_black_echo_example_prefers_named_special_edition_and_keeps_all_twelve(releases):
    import json
    from pathlib import Path
    from narratarr.sources.prowlarr import tidy_title
    config.update({'sabnzbd_url':'http://client','sabnzbd_api_key':'synthetic'})
    rows=json.loads((Path(__file__).parent/'fixtures/black_echo_releases.json').read_text())
    for i,row in enumerate(rows):
        releases.append(Details(url=f'https://example.org/black-echo/{i}',title=tidy_title(row['release']),**row))
    found=await wanted.find_releases(BLACK_ECHO)
    assert len(found)==12
    assert wanted.best(found)['url']=='https://example.org/black-echo/1'
    special=next(r for r in found if r['url'].endswith('/1'))
    assert special['match']==100
    assert special['release_analysis']['requested_edition_match'] is True
    assert special['release_analysis']['narrators']==[]  # edition name doesn't prove Titus
    plain=next(r for r in found if r['url'].endswith('/0'))
    assert plain['match']==100 and plain['release_analysis']['automatic_ok'] is True
    assert plain['release_analysis']['edition']=='unknown'
    dick=next(r for r in found if r['url'].endswith('/3'))
    assert dick['release_analysis']['narrators']==['Dick Hill']
    assert 'narrator_conflict' in codes(dick['release_analysis'])
    assert wanted.best([dick]) is None
    pack=next(r for r in found if r['url'].endswith('/4'))
    assert 'collection' in codes(pack['release_analysis'])
    assert wanted.best([pack]) is None
    for ending in ('/5','/6','/7','/8'):
        item=next(r for r in found if r['url'].endswith(ending))
        assert item['duplicate']['kind']=='possible'


def test_known_narrator_match_is_positive_evidence_without_penalizing_unknown():
    known=analyze('The Black Echo narrated by Titus Welliver [MP3]', book=BLACK_ECHO)
    unknown=analyze('The Black Echo [M4B]',book=BLACK_ECHO)
    assert known['narrator_match'] is True
    assert unknown['narrator_match'] is False
    assert unknown['automatic_ok'] is True


def test_series_range_requires_series_evidence_not_a_bitrate_range():
    pack=analyze('Harry Bosch 1-5 Michael Connelly - The Black Echo.rar',book=BLACK_ECHO)
    single=analyze('Michael Connelly - The Black Echo [64-128 kbps]',book=BLACK_ECHO)
    assert 'collection' in codes(pack) and not pack['automatic_ok']
    assert 'collection' not in codes(single) and single['automatic_ok']


@pytest.mark.parametrize('example,expected_count',[('project_hail_mary',4),('a_man_called_ove',7),('a_promised_land',5),('becoming',8)])
async def test_further_user_examples_preserve_uncertainty_and_all_choices(releases,monkeypatch,example,expected_count):
    import json
    from pathlib import Path
    from narratarr.sources.prowlarr import tidy_title
    fixture=json.loads((Path(__file__).parent/'fixtures/additional_release_examples.json').read_text())[example]
    book=fixture['book']
    config.update({'sabnzbd_url':'http://client','sabnzbd_api_key':'synthetic'})
    monkeypatch.setattr(wanted,'ebook_indexers',lambda:wanted.get_source('prowlarr'))
    for i,row in enumerate(fixture['items']):
        releases.append(Details(url=f'https://example.org/{example}/{i}',title=tidy_title(row['release']),**row))
    found=await wanted.find_releases(book)
    assert len(found)==expected_count
    assert wanted.best(found)['url']==f'https://example.org/{example}/0'
    assert all(row['release_analysis']['narrators']==[] for row in found)
    assert all(row['release_analysis']['narrator_match'] is False for row in found)
    if book['kind']=='ebook':
        assert {row['format'] for row in found}=={'EPUB','AZW3'}
        mixed=next(r for r in found if r['url'].endswith('/2'))
        assert 'format_ambiguity' in codes(mixed['release_analysis'])
        assert all(row['release_analysis']['automatic_ok'] for row in found if row['url'].endswith(('/0','/3')))
        # Preserve opaque request chatter and the original selection identity.
        # It is title uncertainty, rather than the format warning, that needs review.
        for row in found:
            if row['url'].endswith(('/1','/2')):
                assert 'title_uncertain' in codes(row['release_analysis'])
                assert row['match'] < wanted.AUTO_MATCH
    elif example=='a_man_called_ove':
        partial=next(r for r in found if r['url'].endswith('/4'))
        assert 'possible_partial' in codes(partial['release_analysis'])
        assert partial['release_analysis']['automatic_ok'] is True
        assert all(not row.get('duplicate') for row in found)
    elif example=='a_promised_land':
        summary=next(r for r in found if r['url'].endswith('/3'))
        assert 'summary' in codes(summary['release_analysis'])
        assert wanted.best([summary]) is None
    elif example=='becoming':
        mp3s=[next(r for r in found if r['url'].endswith('/'+n)) for n in ('2','5')]
        assert mp3s[0]['duplicate']==mp3s[1]['duplicate']
        assert mp3s[0]['duplicate']['kind']=='possible'
        for row in found:
            if 'Unabridged' in row['release']:
                assert 'unabridged' in codes(row['release_analysis'])
                assert 'abridged' not in codes(row['release_analysis'])
                assert row['release_analysis']['automatic_ok']


@pytest.mark.parametrize('technical', ['64-128 kbit/s','64-128 kbits/s','64-128 kb/s','24-48 kHz','24-48 MHz','24-48.1 kHz'])
def test_technical_audio_ranges_are_not_series_packs(technical):
    book={'title':'Dune','author':'Frank Herbert','kind':'audiobook','series':[{'title':'Dune','sequence':'1'}]}
    result=analyze(f'Frank Herbert - Dune [{technical}] [MP3]',book=book)
    assert 'collection' not in codes(result)
    assert result['automatic_ok']


@pytest.mark.parametrize('metadata',['64kbps MP3','64 kbps MP3','64 kbit/s MP3','VBR MP3','by William Gibson [M4B]'])
def test_narrator_credit_stops_before_technical_or_author_suffixes(metadata):
    book={**BOOK,'narrators':['Robertson Dean']}
    result=analyze(f'William Gibson - Neuromancer read by Robertson Dean {metadata}',book=book)
    assert result['narrators']==['Robertson Dean']
    assert result['automatic_ok']


@pytest.mark.parametrize('title', ['A Summary of Everything', 'The Summary'])
def test_summary_in_the_book_title_is_not_automatically_shortened_content(title):
    assert analyze(f'{title} by William Gibson [MP3]',book={**BOOK,'title':title})['automatic_ok']


def test_requested_summary_can_still_be_selected_deliberately():
    result=analyze('Blinkist summary: A Promised Land by Barack Obama [MP3]',
                   book={'title':'A Promised Land: Summary','author':'Barack Obama','kind':'audiobook'})
    assert 'summary' in codes(result)
    assert result['automatic_ok']


@pytest.mark.parametrize('kind',['audiobook','ebook'])
def test_a_summary_cannot_substitute_for_the_requested_full_book(kind):
    result=analyze('Blinkist summary: A Promised Land by Barack Obama [EPUB]',
                   book={'title':'A Promised Land','author':'Barack Obama','kind':kind})
    assert 'summary' in codes(result)
    assert result['automatic_ok'] is False
