"""Server-sent events: the version counter, the stream, the ETag, and the frontend's use of them.

Issue #23: the shelf was polled every two seconds from every tab. These tests pin the replacement —
every library write moves the version, the stream says so, a reconnecting client can tell it missed
something, and a refetch it doesn't need is a 304.
"""

import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN
from narratarr import api, db, events

PACKAGE = Path(__file__).parent.parent / "narratarr"
SOURCE = (PACKAGE / "static" / "app.js").read_text()


@pytest.fixture(autouse=True)
def fresh_counter(monkeypatch):
    """The version counter and the stream slots belong to one run of the server, not to a test.

    Progress saves are deliberately quiet for a while after a bump, so each test starts with a
    counter that has just been silent forever rather than whatever the test before it left.
    """
    monkeypatch.setattr(events, "_state", {"version": 0, "coalesced_at": None})
    monkeypatch.setattr(events, "_open", {})


# ---- the counter: every mutation, and only mutations --------------------------------------


def _book(**extra):
    return db.insert({"title": "Dune", "author": "Frank Herbert", "kind": "audiobook",
                      "source": "audiobookbay", "source_url": "https://example.test/dune",
                      "status": "wanted", **extra})


def test_adding_a_book_moves_the_version():
    before = events.library_version()
    _book()
    assert events.library_version() > before


def test_changing_a_book_moves_the_version():
    book = _book()
    before = events.library_version()
    db.update(book["id"], status="downloading")
    assert events.library_version() > before


def test_removing_a_book_moves_the_version():
    book = _book()
    before = events.library_version()
    db.delete(book["id"])
    assert events.library_version() > before


def test_recording_someones_place_moves_the_version():
    """The shelf shows how far you got, so a position is a library change like any other."""
    book = _book()
    before = events.library_version()
    db.save_progress(1, book["id"], position=42.0, duration=3600.0)
    assert events.library_version() > before


def test_the_first_progress_save_bumps_even_on_a_freshly_booted_machine(monkeypatch):
    """time.monotonic() counts from boot, and a CI runner can be less than a minute old. Treating
    "no coalesced bump yet" as 0.0 made `now - 0.0` smaller than the window there, so the first
    save of the run was swallowed and the shelf stayed stale until something else wrote."""
    monkeypatch.setattr(events.time, "monotonic", lambda: 30.0)  # the box booted half a minute ago
    book = _book()
    before = events.library_version()
    db.save_progress(1, book["id"], position=42.0, duration=3600.0)
    assert events.library_version() > before


def test_a_position_saved_again_a_moment_later_does_not_move_the_version():
    """A player saves every ten seconds; bumping on each would refetch every tab that often."""
    book = _book()
    db.save_progress(1, book["id"], position=42.0, duration=3600.0)
    before = events.library_version()
    db.save_progress(1, book["id"], position=52.0, duration=3600.0)
    assert events.library_version() == before


def test_a_position_saved_a_while_later_moves_it_again(monkeypatch):
    book = _book()
    db.save_progress(1, book["id"], position=42.0, duration=3600.0)
    before = events.library_version()
    monkeypatch.setitem(events._state, "coalesced_at", time.monotonic() - events.PROGRESS_BUMP_SECONDS - 1)
    db.save_progress(1, book["id"], position=52.0, duration=3600.0)
    assert events.library_version() > before


def test_finishing_a_book_always_shows_straight_away():
    """The one progress save that can't wait: it changes the shelf, not just a number on it."""
    book = _book()
    db.save_progress(1, book["id"], position=42.0, duration=3600.0)
    before = events.library_version()
    db.save_progress(1, book["id"], finished=True)
    assert events.library_version() > before


def test_removing_a_user_moves_the_version():
    """Deleting an account blanks the 'asked for by' name on its books without touching a row."""
    from narratarr import users

    made = users.create("gone", "password-1")
    before = events.library_version()
    users.delete(made["id"])
    assert events.library_version() > before


def test_reading_the_library_does_not_move_the_version():
    _book()
    before = events.library_version()
    db.list_books()
    db.get(1)
    assert events.library_version() == before


def test_every_runtime_write_to_the_books_table_goes_through_a_bump():
    """The counter is only complete if the writes to `books` are the ones that bump.

    A missed mutation is a stale shelf, which is the very thing polling was covering for, so this
    checks the module that owns the table rather than trusting each caller. `init()` is excluded on
    purpose: it repairs rows at startup, before a client can be connected to miss anything.
    """
    source = (PACKAGE / "db.py").read_text()
    runtime = source[: source.index("def init(")] + source[source.index("def _row("):]
    writes = re.findall(r"(?:UPDATE|INSERT INTO|DELETE FROM)\s+books\b", runtime)
    assert len(writes) == 3, writes          # insert, update, delete
    assert source.count("events.bump(") == 4, source.count("events.bump(")   # those three, plus progress


# ---- the message format ------------------------------------------------------------------


def test_a_frame_is_one_sse_message_of_compact_json():
    assert events.frame("library_changed", version=7) == 'data: {"type":"library_changed","version":7}\n\n'


def test_the_heartbeat_is_short_enough_for_a_proxy():
    # nginx and Nginx Proxy Manager drop a quiet connection well before this.
    assert events.HEARTBEAT_SECONDS <= 30


def test_the_heartbeat_is_a_named_event_rather_than_a_comment():
    """`: ping` is an SSE comment: no browser ever sees it, so a proxy that holds the stream open
    without delivering anything looks exactly like a healthy one. A named event does reach the
    client, which can then stop trusting the stream."""
    assert events.ping() == "event: ping\ndata: {}\n\n"


# ---- the stream --------------------------------------------------------------------------


@pytest.fixture
def client():
    c = TestClient(api.app)
    c.__enter__()
    c.app.state.worker.poke = lambda: None
    yield c
    c.__exit__(None, None, None)


def _messages(response, count, timeout=5.0):
    """Read `count` data frames from a streaming response without waiting for it to end."""
    found, lines = [], response.iter_lines()
    for line in lines:
        if line.startswith("data: "):
            found.append(json.loads(line[6:]))
        if len(found) == count:
            break
    return found


def test_the_stream_starts_by_saying_what_version_it_has(client):
    version = events.library_version()
    with client.stream("GET", "/api/events") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no"
        assert r.headers["cache-control"] == "no-cache"
        first = _messages(r, 1)[0]
    assert first == {"type": "library_changed", "version": version}


def test_the_stream_reports_a_change_while_it_is_open(client, monkeypatch):
    monkeypatch.setattr(events, "TICK_SECONDS", 0.02)
    with client.stream("GET", "/api/events") as r:
        lines = r.iter_lines()
        handshake = json.loads(next(l for l in lines if l.startswith("data: "))[6:])
        db.update(_book()["id"], status="downloading")
        second = json.loads(next(l for l in lines if l.startswith("data: "))[6:])
    assert second["version"] > handshake["version"]
    assert second["type"] == "library_changed"


def test_the_stream_sends_a_ping_when_nothing_happens(client, monkeypatch):
    monkeypatch.setattr(events, "TICK_SECONDS", 0.01)
    monkeypatch.setattr(events, "HEARTBEAT_SECONDS", 0.03)
    with client.stream("GET", "/api/events") as r:
        # A comprehension would wait for the stream to end, and it never does.
        seen = []
        for line in r.iter_lines():
            if line.startswith("event: "):
                seen.append(line)
                break
        assert seen == ["event: ping"]


def test_one_account_cannot_hold_endless_streams(client, monkeypatch):
    """Each tab is a connection the browser wants back (~6 per host on plain HTTP)."""
    monkeypatch.setattr(events, "MAX_STREAMS_PER_USER", 1)
    assert events.claim(ADMIN["id"])                       # a tab that never let go
    assert client.get("/api/events").status_code == 429
    events.release(ADMIN["id"])
    assert not events._open


def test_the_stream_limit_is_per_person_not_per_server(monkeypatch):
    monkeypatch.setattr(events, "MAX_STREAMS_PER_USER", 1)
    assert events.claim(1) and not events.claim(1)  # one person's tabs are their own business
    assert events.claim(2)
    events.release(1)
    events.release(2)
    assert not events._open


# ---- the ETag: a refetch that has nothing to do is cheap ----------------------------------


def test_the_library_carries_an_etag_and_answers_a_matching_one_with_304(client):
    first = client.get("/api/library")
    assert first.status_code == 200
    tag = first.headers["etag"]
    assert tag == f'W/"{events.EPOCH}-{ADMIN["id"]}-{events.library_version()}"'

    again = client.get("/api/library", headers={"If-None-Match": tag})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == tag


def test_one_persons_shelf_is_never_another_persons_304(client, monkeypatch):
    """A shared phone, or a caching proxy in front of the house: the tag has to name the viewer,
    because the books it describes carry that viewer's own place in each one."""
    from narratarr import auth

    mine = client.get("/api/library")
    monkeypatch.setattr(auth, "current_user", lambda request: {**ADMIN, "id": 2, "username": "someone-else"})
    theirs = client.get("/api/library")
    assert mine.headers["etag"] != theirs.headers["etag"]
    stale = client.get("/api/library", headers={"If-None-Match": mine.headers["etag"]})
    assert stale.status_code == 200


def test_the_library_may_not_be_stored_by_anything_shared(client):
    was = client.get("/api/library")
    assert was.headers["cache-control"] == "private, no-cache"
    assert was.headers["vary"] == "Cookie"
    # The 304 says the same, or a cache that kept the 200 would still hand it to the next person.
    again = client.get("/api/library", headers={"If-None-Match": was.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "private, no-cache"
    assert again.headers["vary"] == "Cookie"


def test_a_restart_makes_a_cached_tag_useless(client, monkeypatch):
    """The counter starts at 0 again after a restart, so a tag must name the run, not just `W/"7"`."""
    tag = client.get("/api/library").headers["etag"]
    monkeypatch.setattr(events, "EPOCH", "0123456789ab")   # the next time the process starts
    stale = client.get("/api/library", headers={"If-None-Match": tag})
    assert stale.status_code == 200
    assert stale.headers["etag"] != tag


def test_the_epoch_is_random_for_every_process():
    source = (PACKAGE / "events.py").read_text()
    assert re.search(r"EPOCH = secrets\.token_hex\(", source)


def test_the_etag_changes_when_the_library_does_and_the_old_one_stops_working(client):
    tag = client.get("/api/library").headers["etag"]
    _book()
    stale = client.get("/api/library", headers={"If-None-Match": tag})
    assert stale.status_code == 200
    assert stale.headers["etag"] != tag
    assert len(stale.json()) == 1


def test_a_book_change_makes_the_previous_etag_worthless(client):
    book = _book()
    tag = client.get("/api/library").headers["etag"]
    db.update(book["id"], status="downloaded")
    assert client.get("/api/library", headers={"If-None-Match": tag}).status_code == 200


# ---- the frontend: the poll is gone, the stream is used, and there is a fallback ----------


def test_the_two_second_poll_is_gone():
    assert "setInterval(refreshLibrary, 2000)" not in SOURCE
    assert "connectLibraryEvents();" in SOURCE


def test_the_frontend_opens_the_events_stream():
    assert 'new EventSource("/api/events")' in SOURCE
    assert 'message.type !== "library_changed"' in SOURCE


def test_the_frontend_refetches_once_per_burst():
    assert "function refetchLibrarySoon()" in SOURCE
    assert "clearTimeout(libraryRefetch)" in SOURCE
    assert re.search(r"LIBRARY_DEBOUNCE\s*=\s*\d+", SOURCE)


def test_the_frontend_falls_back_to_a_slow_poll_when_the_stream_breaks():
    assert "function slowLibraryPoll(on)" in SOURCE
    assert "stream.onerror" in SOURCE
    # 30 seconds, not 2: the fallback is a safety net, not the design.
    assert re.search(r"LIBRARY_SLOW_POLL\s*=\s*30000", SOURCE)
    assert re.search(r"LIBRARY_RETRY\s*=\s*30000", SOURCE)


def test_a_reconnect_does_not_trust_what_it_rendered():
    """The version is the whole point: after a gap, look once rather than assume."""
    assert "state.eventsVersion = 0;" in SOURCE
    assert "if (!state.eventsVersion)" in SOURCE


def test_the_frontend_stops_trusting_a_stream_that_goes_quiet():
    """A buffering proxy holds the stream open and delivers nothing: no data, and no onerror either.
    The ping is the only thing that can tell the client, so it watches for its absence."""
    assert 'addEventListener("ping"' in SOURCE
    assert re.search(r"LIBRARY_SILENCE\s*=\s*45000", SOURCE)
    assert "function watchLibraryStream()" in SOURCE


def test_a_hidden_tab_lets_go_of_its_stream():
    assert 'addEventListener("visibilitychange"' in SOURCE
    assert "if (document.hidden) return" in SOURCE   # don't open one in the first place
    assert "closeLibraryStream();" in SOURCE         # and let go when it goes away


def test_shutdown_does_not_wait_on_the_open_streams():
    assert "timeout_graceful_shutdown" in (PACKAGE / "__main__.py").read_text()


def test_an_old_browser_without_eventsource_still_works():
    assert 'typeof EventSource !== "function"' in SOURCE
