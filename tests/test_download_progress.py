"""Slow progress storage must not stall the cloud HTTP downloader or its event loop."""

import asyncio
import sqlite3
import threading
from types import SimpleNamespace

import httpx
import pytest

from narratarr import db, worker
from narratarr.worker import Worker


def download_worker(payload=b"audio" * 100):
    return Worker(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload)))


def download_files(payload, name="book.mp3"):
    return [{"filename": name, "filesize": len(payload), "download": "https://files.example/book"}]


@pytest.mark.parametrize("commit_seconds", [0.0, 0.74, 0.75, 0.9, 4.0])
async def test_slow_progress_commit_does_not_report_again_for_every_buffer(tmp_path, monkeypatch, commit_seconds):
    # An instant 1 MiB response needs one report, even when that report takes longer
    # than the reporting interval. Advancing a fake clock avoids wall-clock assertions.
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now))
    updates = []

    def update(book_id, **changes):
        updates.append(changes)
        clock.now += commit_seconds

    monkeypatch.setattr(db, "update", update)
    payload = b"x" * (1 << 20)
    await download_worker(payload)._download(1, download_files(payload), tmp_path)

    assert (tmp_path / "book.mp3").read_bytes() == payload
    assert len(updates) == 1


async def test_slow_progress_commit_yields_to_other_tasks(tmp_path, monkeypatch):
    entered, released = threading.Event(), threading.Event()

    def update(book_id, **changes):
        entered.set()
        if not released.wait(2):
            raise RuntimeError("The progress write blocked the event loop")

    monkeypatch.setattr(db, "update", update)

    async def release_from_event_loop():
        assert await asyncio.to_thread(entered.wait, 2)
        released.set()

    notifier = asyncio.create_task(release_from_event_loop())
    payload = b"audio"
    try:
        await download_worker(payload)._download(1, download_files(payload), tmp_path)
    finally:
        released.set()
        await notifier

    assert (tmp_path / "book.mp3").read_bytes() == payload


async def test_cancellation_waits_for_an_in_flight_progress_write(tmp_path, monkeypatch):
    entered, released, committed = threading.Event(), threading.Event(), threading.Event()

    def update(book_id, **changes):
        entered.set()
        if not released.wait(2):
            raise RuntimeError("The progress write blocked cancellation")
        committed.set()

    monkeypatch.setattr(db, "update", update)
    instance = download_worker(b"audio")
    task = asyncio.create_task(instance._download(1, download_files(b"audio"), tmp_path))
    instance.running[1] = task
    cancel = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        cancel = asyncio.create_task(instance.cancel_and_wait(1))
        await asyncio.sleep(0)
        assert not cancel.done(), "A write must not outlive cancellation and overwrite later state"
        released.set()
        await cancel
        assert committed.is_set()
        assert task.cancelled()
        assert 1 not in instance.threads
    finally:
        released.set()
        await asyncio.gather(task, *([cancel] if cancel is not None else []), return_exceptions=True)


@pytest.mark.parametrize("write_fails", [False, True])
async def test_shutdown_drains_an_in_flight_progress_write(tmp_path, monkeypatch, write_fails):
    entered, released, finished = threading.Event(), threading.Event(), threading.Event()

    def update(book_id, **changes):
        entered.set()
        assert released.wait(2), "Test did not release progress write"
        finished.set()
        if write_fails:
            raise sqlite3.OperationalError("synthetic shutdown commit failure")

    monkeypatch.setattr(db, "update", update)
    instance = download_worker(b"audio")
    task = asyncio.create_task(instance._download(1, download_files(b"audio"), tmp_path))
    instance.running[1] = task
    stopping = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        stopping = asyncio.create_task(instance.stop())
        # Let stop cancel and gather the running coroutine, while the write remains blocked.
        for _ in range(5):
            await asyncio.sleep(0)
        assert not stopping.done(), "A progress write must not outlive worker shutdown"
        released.set()
        await stopping
        assert task.cancelled()
        assert finished.is_set()
        assert not instance.threads
    finally:
        released.set()
        await asyncio.gather(task, *([stopping] if stopping else []),
                             *list(instance.threads.values()), return_exceptions=True)


async def test_paced_stream_keeps_reporting_after_slow_commits(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now))
    updates = []

    def update(book_id, **changes):
        updates.append(changes)
        clock.now += 0.9

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(6):
                clock.now += 0.5
                yield b"x" * (1 << 16)

    monkeypatch.setattr(db, "update", update)
    instance = Worker(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream())))
    payload = b"x" * (6 << 16)
    await instance._download(1, download_files(payload), tmp_path)
    assert (tmp_path / "book.mp3").read_bytes() == payload
    assert len(updates) == 3
    assert [round(report["progress"]) for report in updates] == [17, 50, 83]


async def test_concurrent_books_can_report_without_blocking_each_other(tmp_path, monkeypatch):
    entered = {book_id: threading.Event() for book_id in (1, 2)}
    released = threading.Event()

    def update(book_id, **changes):
        entered[book_id].set()
        assert released.wait(2), "Concurrent progress writes did not yield"

    monkeypatch.setattr(db, "update", update)
    instance = download_worker(b"audio")
    folders = [tmp_path / str(book_id) for book_id in (1, 2)]
    for folder in folders:
        folder.mkdir()
    tasks = [asyncio.create_task(instance._download(book_id, download_files(b"audio"), folder))
             for book_id, folder in zip((1, 2), folders)]
    try:
        for event in entered.values():
            assert await asyncio.to_thread(event.wait, 2)
        assert set(instance.threads) == {1, 2}
    finally:
        released.set()
        await asyncio.gather(*tasks)
    assert all((folder / "book.mp3").read_bytes() == b"audio" for folder in folders)
    assert not instance.threads


async def test_progress_write_error_is_not_lost(tmp_path, monkeypatch):
    def update(book_id, **changes):
        raise sqlite3.OperationalError("synthetic commit failure")

    monkeypatch.setattr(db, "update", update)
    payload = b"audio"
    with pytest.raises(sqlite3.OperationalError, match="synthetic commit failure"):
        await download_worker(payload)._download(1, download_files(payload), tmp_path)


async def test_multifile_download_finishes_reports_before_returning(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now))
    updates = []

    def update(book_id, **changes):
        clock.now += 1
        updates.append(changes)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            clock.now += 1
            yield b"audio"

    def respond(request):
        return httpx.Response(200, stream=Stream())

    monkeypatch.setattr(db, "update", update)
    instance = Worker(transport=httpx.MockTransport(respond))
    files = download_files(b"audio", "part1.mp3") + download_files(b"audio", "part2.mp3")
    await instance._download(1, files, tmp_path)

    assert (tmp_path / "part1.mp3").read_bytes() == b"audio"
    assert (tmp_path / "part2.mp3").read_bytes() == b"audio"
    assert [report["progress"] for report in updates] == [50, 100]
    assert [report["detail"] for report in updates] == [
        "Downloading 1 of 2 · part1.mp3", "Downloading 2 of 2 · part2.mp3"]
    assert all(report["speed"] >= 0 for report in updates)
    assert not instance.threads


async def test_http_failure_does_not_write_progress(tmp_path, monkeypatch):
    updates = []
    monkeypatch.setattr(db, "update", lambda *args, **kwargs: updates.append(kwargs))
    instance = Worker(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
    with pytest.raises(httpx.HTTPStatusError):
        await instance._download(1, download_files(b"audio"), tmp_path)
    assert updates == []
    assert not (tmp_path / "book.mp3").exists()
