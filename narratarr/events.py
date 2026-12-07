"""Server-sent events: a version counter for the library, and the stream that carries it.

The library used to be polled from every open tab every two seconds — about 43,000 requests a day
against a shelf that changes a handful of times — which is what issue #23 is about. The server now
pushes instead, and every message carries a version so a client that lost the connection can tell
whether it missed anything.

The version is a plain integer bumped by db.py on every write to a book or to someone's place in
one. Writes happen on worker threads, so the counter is deliberately the dumbest thing that works:
reading and incrementing an int needs no lock, no queue and no event loop handle. Each open stream
looks at the counter twice a second and sends a frame when the number has moved.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator

# Seconds between heartbeat frames. Proxies (nginx, Nginx Proxy Manager) close a connection that has
# been silent for a while, and a buffering one holds a stream open *without* delivering the pings it
# isn't forwarding — a comment line never reaches the client, so it can't tell the stream is stuck.
# A named event does: the client hears it, and falls back to polling when it stops arriving.
HEARTBEAT_SECONDS = 20

# How often one open stream looks at the counter. Sets the worst-case delay between a book being
# filed and the shelf showing it, and replaces the two-second poll with half a second.
# ponytail: one timer per open stream, not a subscriber registry. A handful of tabs is nothing;
# if hundreds ever connect, swap this for queues fed by bump() via call_soon_threadsafe.
TICK_SECONDS = 0.5

# A player saves its position every ten seconds. Bumping on each of those would make every tab of
# every user refetch the whole shelf that often — nearly the poll this replaces. The shelf shows
# where someone got to, not to the second, so one save in this many seconds announces itself.
PROGRESS_BUMP_SECONDS = 60

# A tag for this run of the process. The counter starts again at 0 on restart, so a tag a browser
# cached before one could match entirely different data after it; this makes each run's tags unique.
EPOCH = secrets.token_hex(6)

# One stream per open tab, and a browser allows about six connections per host on plain HTTP, so a
# few tabs each is normal. Past this something has leaked them, and they are holding connections the
# rest of the page needs.
MAX_STREAMS_PER_USER = 8

# coalesced_at is None when no coalesced bump has landed yet. It must never be 0.0: monotonic()
# counts from boot, and on a freshly booted machine "now minus zero" can be smaller than the
# coalescing window, which would swallow the first progress save of the run for no reason.
_state: dict = {"version": 0, "coalesced_at": None}
_open: dict[int, int] = {}


def library_version() -> int:
    return _state["version"]


def bump(coalesce_seconds: float = 0.0) -> int:
    """A book or someone's place in one changed. Called from db.py writes, on any thread.

    `coalesce_seconds` drops this bump if one just like it landed inside that window, which is how a
    stream of position saves becomes an occasional refetch instead of a constant one. Saves that ask
    for it are tracked apart from the rest, so a book filed a moment ago doesn't swallow one.
    """
    now = time.monotonic()
    if coalesce_seconds:
        last = _state["coalesced_at"]
        if last is not None and now - last < coalesce_seconds:
            return _state["version"]
        _state["coalesced_at"] = now
    _state["version"] += 1
    return _state["version"]


def library_etag(user_id: int | None) -> str:
    """The shelf is per viewer (db._books adds that viewer's own place in each book), so a tag is
    only ever good for one person — and, because of EPOCH, only for one run of the server."""
    return f'W/"{EPOCH}-{user_id or 0}-{library_version()}"'


# ---- how many streams one person may hold ------------------------------------------------


def claim(user_id: int | None) -> bool:
    """Take one of this user's stream slots, or say no. Called from the event loop, so no lock."""
    # ponytail: a plain dict, only ever touched from the event loop. A lock if that stops being true.
    key = user_id or 0
    if _open.get(key, 0) >= MAX_STREAMS_PER_USER:
        return False
    _open[key] = _open.get(key, 0) + 1
    return True


def release(user_id: int | None) -> None:
    key = user_id or 0
    left = _open.get(key, 0) - 1
    if left > 0:
        _open[key] = left
    else:
        _open.pop(key, None)


# ---- the frames --------------------------------------------------------------------------


def frame(kind: str, **fields) -> str:
    """One SSE message. Compact JSON, because this text goes down the wire every time."""
    return f"data: {json.dumps({'type': kind, **fields}, separators=(',', ':'))}\n\n"


def ping() -> str:
    """A named event, so onmessage ignores it: the client only needs to know the stream is alive."""
    return "event: ping\ndata: {}\n\n"


async def stream(user_id: int | None) -> AsyncIterator[str]:
    """One client's stream. It takes a slot from claim() and gives it back however it ends."""
    try:
        seen = library_version()
        # Straight away, before anything changes: what the server has now. A client that reconnected
        # compares this with what it rendered, which is what makes a dropped connection safe.
        yield frame("library_changed", version=seen)
        loop = asyncio.get_running_loop()
        last = loop.time()
        while True:
            await asyncio.sleep(TICK_SECONDS)
            now = loop.time()
            version = library_version()
            if version != seen:
                seen = version
                last = now
                yield frame("library_changed", version=version)
            elif now - last >= HEARTBEAT_SECONDS:
                last = now
                yield ping()
    finally:
        release(user_id)
