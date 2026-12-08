"""Missing books: entries whose files went away, and what to do about them."""

import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from narratarr import api, audible, auth, config, db, importer, wanted


@pytest.fixture
def client():
    with TestClient(api.app) as c:
        yield c


def add_book(root: Path, name: str, title: str | None = None, author: str = "", **fields) -> dict:
    folder = (root / name).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "01.mp3").write_bytes(b"audio" * 10)
    return db.insert({
        "source": "local", "source_url": importer.url_for(folder), "title": title or name,
        "author": author, "path": str(folder), "status": "completed", "progress": 100,
        "import_mode": "inplace", "added_at": time.time(), "updated_at": time.time(), **fields,
    })


def refill(book: dict) -> None:
    """Put files back where a missing book's entry remembers them."""
    folder = Path(book["path"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "01.mp3").write_bytes(b"audio" * 10)


def test_missing_scan_finds_gone_folders(client, isolated_data):
    lib = Path(config.load().library_dir)
    gone = add_book(lib, "Dune", "Dune", "Frank Herbert")
    kept = add_book(lib, "The Hobbit")
    db.insert({"source": "audible", "source_url": "https://x/y", "title": "Wanted Book",
               "status": "wanted", "added_at": time.time(), "updated_at": time.time()})

    shutil.rmtree(lib / "Dune")
    res = client.get("/api/library/missing").json()
    assert res["checked"] == 2 and res["suspect"] is False
    ids = [b["id"] for b in res["books"]]
    assert gone["id"] in ids and kept["id"] not in ids
    assert all(b["status"] != "wanted" for b in res["books"])


def test_missing_scan_finds_emptied_folders(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune")
    (lib / "Dune" / "01.mp3").unlink()
    (lib / "Dune" / "cover.jpg").write_bytes(b"img")
    assert book["id"] in [b["id"] for b in client.get("/api/library/missing").json()["books"]]


def test_missing_scan_refuses_a_library_thats_not_there(client, isolated_data):
    lib = Path(config.load().library_dir)
    assert not lib.exists()
    r = client.get("/api/library/missing")
    assert r.status_code == 409 and "can't see your library folder" in r.json()["detail"]


def test_missing_scan_refuses_an_empty_library(client, isolated_data):
    lib = Path(config.load().library_dir)
    lib.mkdir(parents=True)
    r = client.get("/api/library/missing")
    assert r.status_code == 409 and "can't see your library folder" in r.json()["detail"]


def test_missing_scan_flags_a_suspicious_pile(client, isolated_data):
    """Five books gone at once may be a drive that fell off rather than five deletions — the
    scan still answers, but flags it so the admin is asked to confirm before acting."""
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    gone = []
    for i in range(5):
        book = add_book(lib, f"Gone {i}")
        shutil.rmtree(book["path"])
        gone.append(book["id"])
    r = client.get("/api/library/missing")
    assert r.status_code == 200
    res = r.json()
    assert res["suspect"] is True and res["checked"] == 6
    assert {b["id"] for b in res["books"]} == set(gone)


def test_missing_scan_ignores_books_that_arent_completed(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    downloading = add_book(lib, "On Its Way")
    db.update(downloading["id"], status="downloading", client_job_id="job1")
    shutil.rmtree(downloading["path"])
    missing = client.get("/api/library/missing").json()["books"]
    assert missing == []


def test_missing_scan_one_at_a_time(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    assert api._scan_lock.acquire(blocking=False)
    try:
        r = client.get("/api/library/missing")
        assert r.status_code == 409 and "already running" in r.json()["detail"]
    finally:
        api._scan_lock.release()


def test_missing_scan_times_out_on_a_dead_drive(client, isolated_data, monkeypatch):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")

    def hang(book):
        time.sleep(5)
        return False

    monkeypatch.setattr(api, "_media_missing", hang)
    monkeypatch.setattr(api, "MISSING_SCAN_SECONDS", 0.1)
    r = client.get("/api/library/missing")
    assert r.status_code == 504 and "didn't answer in time" in r.json()["detail"]
    # The thread behind it finishes eventually and lets the lock go — it isn't lost for good.
    deadline = time.time() + 10
    while not api._scan_lock.acquire(blocking=False):
        assert time.time() < deadline, "the scan lock was never released"
        time.sleep(0.1)
    api._scan_lock.release()


def test_mark_missing_and_wanted(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune", "Dune", "Frank Herbert")
    shutil.rmtree(lib / "Dune")

    r = client.post(f"/api/library/{book['id']}/mark-missing")
    assert r.status_code == 200 and r.json()["status"] == "missing"
    assert db.get(book["id"])["path"] == str((lib / "Dune").resolve())  # where it was stays on record

    # A missing book no longer counts as owned, and drops out of later scans.
    assert wanted.in_library("", "Dune", "Frank Herbert") is None
    assert client.get("/api/library/missing").json()["books"] == []

    r = client.post(f"/api/library/{book['id']}/mark-wanted")
    assert r.status_code == 200 and r.json()["status"] == "wanted"
    assert db.get(book["id"])["path"] == ""


def test_mark_endpoints_refuse_a_book_thats_downloading(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune")
    db.update(book["id"], status="downloading", client_job_id="job1")
    shutil.rmtree(book["path"])

    assert client.post(f"/api/library/{book['id']}/mark-missing").status_code == 409
    assert client.post(f"/api/library/{book['id']}/mark-wanted").status_code == 409
    after = db.get(book["id"])
    assert after["status"] == "downloading" and after["client_job_id"] == "job1"


def test_mark_missing_refuses_a_book_whose_files_are_there(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune")
    r = client.post(f"/api/library/{book['id']}/mark-missing")
    assert r.status_code == 409 and db.get(book["id"])["status"] == "completed"


def test_mark_endpoints_refuse_when_the_library_is_gone(client, isolated_data):
    book = add_book(isolated_data / "shelf", "Dune")  # the configured library_dir was never made
    shutil.rmtree(book["path"])
    assert client.post(f"/api/library/{book['id']}/mark-missing").status_code == 409
    assert client.post(f"/api/library/{book['id']}/mark-wanted").status_code == 409


def test_mark_wanted_rehomes_a_local_book(client, isolated_data):
    """Wanting a missing local book again points it at a catalog — Open Library here — so the
    automatic search actually looks for it."""
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune", "Dune", "Frank Herbert")
    db.update(book["id"], status="missing")  # it went missing earlier
    shutil.rmtree(book["path"])

    r = client.post(f"/api/library/{book['id']}/mark-wanted")
    assert r.status_code == 200
    again = db.get(book["id"])
    assert again["source"] == "openlibrary" and "openlibrary.org/search" in again["source_url"]
    assert again["last_searched"] == 0
    assert book["id"] in [b["id"] for b in wanted.due_for_search()]


def test_mark_wanted_prefers_audible_when_it_knows_the_asin(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune", asin="B00ASIN001")
    shutil.rmtree(book["path"])

    r = client.post(f"/api/library/{book['id']}/mark-wanted")
    assert r.status_code == 200
    again = db.get(book["id"])
    assert again["source"] == "audible" and again["source_url"] == audible.book_url("B00ASIN001")


def test_mark_wanted_keeps_a_catalog_books_own_link(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    folder = (lib / "Dune").resolve()
    book = db.insert({
        "source": "audible", "source_url": audible.book_url("B00ASIN001"), "title": "Dune",
        "author": "Frank Herbert", "asin": "B00ASIN001", "path": str(folder), "status": "completed",
        "progress": 100, "added_at": time.time(), "updated_at": time.time(),
    })
    (lib / "Dune").mkdir()
    shutil.rmtree(folder)

    r = client.post(f"/api/library/{book['id']}/mark-wanted")
    assert r.status_code == 200
    again = db.get(book["id"])
    assert again["source"] == "audible" and again["source_url"] == audible.book_url("B00ASIN001")


def test_mark_wanted_marks_an_ebooks_link(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    folder = (lib / "Dune.epub").resolve()
    book = db.insert({
        "source": "audible", "source_url": audible.book_url("B00ASIN001") + "#ebook", "title": "Dune",
        "author": "Frank Herbert", "asin": "B00ASIN001", "kind": "ebook", "path": str(folder),
        "status": "completed", "progress": 100, "added_at": time.time(), "updated_at": time.time(),
    })

    r = client.post(f"/api/library/{book['id']}/mark-wanted")
    assert r.status_code == 200
    again = db.get(book["id"])
    assert again["source_url"] == audible.book_url("B00ASIN001") + "#ebook"
    assert again["id"] in [b["id"] for b in wanted.due_for_search()]


def test_mark_wanted_refuses_a_link_thats_taken(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    taken = audible.book_url("B00ASIN001")
    db.insert({"source": "audible", "source_url": taken, "title": "Dune", "author": "Frank Herbert",
               "status": "wanted", "added_at": time.time(), "updated_at": time.time()})
    book = add_book(lib, "Dune", asin="B00ASIN001")  # its catalog link is already that entry's
    shutil.rmtree(book["path"])

    r = client.post(f"/api/library/{book['id']}/mark-wanted")
    assert r.status_code == 409 and "already in your library" in r.json()["detail"]
    assert db.get(book["id"])["status"] == "completed"


def test_import_brings_back_a_missing_book(client, isolated_data):
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")  # the library folder must be there for a book to be marked missing
    src = isolated_data / "shelf"
    book = add_book(src, "Dune")
    shutil.rmtree(book["path"])
    client.post(f"/api/library/{book['id']}/mark-missing")

    refill(book)
    r = client.post("/api/import", json={"folder": str(src), "mode": "inplace",
                                         "books": [{"path": book["path"]}]})
    assert r.json()["added"] == 1
    again = db.get(book["id"])
    assert again["status"] == "completed" and again["progress"] == 100
    assert len(db.list_books()) == 2  # the same entry came back; no duplicate was made


def test_import_a_missing_book_for_copying_queues_it(client, isolated_data, monkeypatch):
    """Re-importing a missing book whose files are elsewhere doesn't call it back: it lines up
    to be copied in like any new book, on the same entry."""
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    src = isolated_data / "shelf"
    book = add_book(src, "Dune")
    shutil.rmtree(book["path"])
    client.post(f"/api/library/{book['id']}/mark-missing")
    monkeypatch.setattr(api._worker(), "poke", lambda: None)  # keep it queued for the assert

    refill(book)
    r = client.post("/api/import", json={"folder": str(src), "mode": "copy",
                                         "books": [{"path": book["path"]}]})
    assert r.json()["added"] == 1
    again = db.get(book["id"])
    assert again["status"] == "queued" and again["path"] == ""
    assert len(db.list_books()) == 2


def test_import_inplace_from_the_recorded_folder_restores(client, isolated_data):
    """A copied-in book remembers its library folder; the files turning up at its import folder
    again is a different path, so it completes as an in-place book at the new path."""
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    src = isolated_data / "shelf"
    folder = (src / "Dune").resolve()
    folder.mkdir(parents=True)
    book = db.insert({  # imported by copy long ago: its link is the shelf folder, its files were in the library
        "source": "local", "source_url": importer.url_for(folder), "title": "Dune",
        "path": str(lib / "Dune"), "status": "missing", "import_mode": "copy",
        "added_at": time.time(), "updated_at": time.time(),
    })
    (folder / "01.mp3").write_bytes(b"audio" * 10)

    r = client.post("/api/import", json={"folder": str(src), "mode": "inplace",
                                         "books": [{"path": str(folder)}]})
    assert r.json()["added"] == 1
    again = db.get(book["id"])
    assert again["status"] == "completed" and again["path"] == str(folder)
    assert len(db.list_books()) == 2


def test_listeners_cant_remove_a_missing_book_they_asked_for(client, isolated_data, monkeypatch):
    """A missing book is still in the library, so it isn't the listener's to take back."""
    lib = Path(config.load().library_dir)
    add_book(lib, "Kept")
    book = add_book(lib, "Dune")
    db.update(book["id"], status="missing", requested_by=2)
    listener = {"id": 2, "username": "lis", "role": "listener", "created_at": 0}
    monkeypatch.setattr(auth, "current_user", lambda request: listener)
    assert client.delete(f"/api/library/{book['id']}").status_code == 403
    assert db.get(book["id"]) is not None


def test_listeners_cant_reconcile(client, monkeypatch):
    listener = {"id": 2, "username": "lis", "role": "listener", "created_at": 0}
    monkeypatch.setattr(auth, "current_user", lambda request: listener)
    assert client.get("/api/library/missing").status_code == 403
    assert client.post("/api/library/1/mark-missing").status_code == 403
    assert client.post("/api/library/1/mark-wanted").status_code == 403
