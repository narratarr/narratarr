"""Turn a download's MP3 tracks into one M4B before it is filed.

Runs between "fill" and "move/rename": `Worker._finish()` (`worker.py`) calls `to_m4b()` while the
download is still in the temp folder, so the library receives a single tagged M4B instead of a
folder of MP3s. The MP3s are never modified — for a torrent they are hard links to the files the
client is seeding, and writing through them would rewrite what is being seeded.

Two rules decide the order of everything below, because this is the code that deletes files:

1. **Nothing is deleted until a verified replacement exists.** The encode goes to `.m4b.part`, its
   duration is checked against the summed inputs (ffmpeg exits 0 on a truncated decode, so the
   extension proves nothing), the tags are written, and only then are the originals removed. If any
   step fails while the originals are still there, the partial file is removed and the download is
   filed exactly as it arrived.
2. **Only a hardlinked copy is ever deleted.** A torrent's tracks are hard links to seeding files, so
   dropping the name frees no data and the client keeps seeding. For Usenet, debrid, direct and
   local imports the file in the temp folder is the only copy there is, and a lossy re-encode is not
   worth it.

Nothing here fails a download. Any problem returns None and the caller files the MP3s as it always
has.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import config, media, tidy
from .importer import _tags

log = logging.getLogger("narratarr.convert")

CONVERT_TIMEOUT = 30 * 60  # a long audiobook is minutes of CPU, not hours
BITRATE_RANGE = (48, 320)
CHAPTER_TIMEBASE = "1/1000"
# How far the output may differ from the summed inputs before it is considered truncated. Track
# durations from MP3 headers are approximate, so this is a tolerance, not a checksum.
DURATION_TOLERANCE = 0.01
DURATION_SLACK = 2.0  # seconds, so a two-track 45-minute book isn't failed by rounding


def available() -> bool:
    """Is ffmpeg usable here? Docker images built before this feature won't have it."""
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def needs_conversion(folder: Path) -> bool:
    """True only for a folder of MP3s and nothing else playable.

    A payload that already has an M4B, or holds FLAC/AAC/OGG, is left alone: converting those is a
    different decision nobody asked for, and a folder with both formats already has what this
    feature exists to produce.
    """
    files = media.audio_files(folder)
    if not files:
        return False
    return all(f.suffix.lower() == ".mp3" for f in files)


def only_copy_here(files: list[Path]) -> bool:
    """True when these files are hard links, i.e. a torrent client still holds the data.

    A file with one link is the only copy of itself: deleting it after a lossy re-encode throws the
    download away if the M4B turns out to be worse than the tracks.
    """
    try:
        return all(f.stat().st_nlink > 1 for f in files)
    except OSError:
        return False  # can't tell: assume it is the only copy


def _concat_escape(path: Path) -> str:
    """One line for ffmpeg's concat demuxer.

    With `-safe 0` a newline in the name would start a second directive, so a name carrying CR or LF
    is refused outright rather than escaped.
    """
    name = str(path.resolve())
    if "\n" in name or "\r" in name:
        raise ValueError(f"refusing a file name with a line break: {name!r}")
    return name.replace("'", "'\\''")


def _meta_escape(value: str) -> str:
    """Escape a value for ffmetadata, which is line-oriented and backslash-sensitive."""
    text = " ".join(str(value).split())  # a newline would end the field
    for char in ("\\", "=", ";", "#"):
        text = text.replace(char, "\\" + char)
    return text


def _chapter_titles(files: list[Path]) -> list[str]:
    titles: list[str] = []
    for index, f in enumerate(files, start=1):
        try:
            title = (_tags(f) or {}).get("title") or ""
        except Exception:  # noqa: BLE001 - an unreadable tag is not a reason to skip the file
            title = ""
        titles.append(_meta_escape(title) or f"Chapter {index}")
    return titles


def build_inputs(files: list[Path], durations: list[float], book: dict) -> tuple[str, str]:
    """The concat list and the ffmetadata document for one ffmpeg pass.

    Chapters come from the track boundaries: each MP3 becomes one chapter, starting where the
    previous one ended. Cumulative milliseconds, so the timeline is exact even when ffmpeg's
    own rounding of a single track is not.
    """
    if len(files) != len(durations):
        raise ValueError("a duration per track is needed to build chapters")
    listing = "\n".join(f"file '{_concat_escape(f)}'" for f in files) + "\n"
    titles = _chapter_titles(files)
    lines = [
        ";FFMETADATA1",
        f"title={_meta_escape(book.get('title') or '')}",
        f"artist={_meta_escape(book.get('author') or '')}",
        f"album={_meta_escape(book.get('title') or '')}",
    ]
    album_artist = _meta_escape(book.get("author") or "")
    if album_artist:
        lines.append(f"album_artist={album_artist}")
    start = 0
    for seconds, title in zip(durations, titles):
        end = start + max(round(seconds * 1000), 1)
        lines += [
            "[CHAPTER]",
            f"TIMEBASE={CHAPTER_TIMEBASE}",
            f"START={start}",
            f"END={end}",
            f"title={title}",
        ]
        start = end
    return listing, "\n".join(lines) + "\n"


def _duration(path: Path, stop=None) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-f", "mp3" if path.suffix.lower() == ".mp3" else "mp4",
         "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, timeout=120, check=True,
    )
    return float(out.stdout.strip())


def _cover(folder: Path) -> Path | None:
    for name in ("cover.jpg", "cover.jpeg", "cover.png"):
        candidate = folder / name
        if candidate.is_file():
            return candidate
    return None


def _cmd(list_file: Path, meta_file: Path, cover: Path | None, out: Path, settings) -> list[str]:
    # -map_metadata 1 / -map_chapters 1 take tags and chapters from the ffmetadata input, so the
    # chapter list survives the concat. Re-encoding to AAC is required: MP3 and MP4 do not share a
    # codec, whatever the container. -protocol_whitelist file stops a concat entry from naming a
    # protocol (http:, pipe:), and -f mp3 tells ffmpeg what the inputs are instead of sniffing.
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-f", "ffmetadata", "-i", str(meta_file),
    ]
    if cover is not None:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "2:v", "-c:v", "mjpeg",
                "-disposition:v", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += [
        "-map_metadata", "1", "-map_chapters", "1",
        "-c:a", "aac",
        "-b:a", f"{int(settings.convert_bitrate_kbps)}k",
        "-ac", str(int(settings.convert_channels)),
        "-movflags", "+faststart",
        # The output name ends in ".m4b.part" while it is being written, so the muxer has to be told
        # what it is rather than guessed from the extension.
        "-f", "ipod",
        str(out),
    ]
    return cmd


def _ffmpeg(cmd: list[str], stop=None) -> None:
    """Run ffmpeg, stopping it if the download is cancelled or the whole run is shutting down."""
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    while True:
        try:
            _, err = proc.communicate(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if stop is not None and stop.is_set():
                proc.kill()
                proc.communicate()
                raise RuntimeError("cancelled") from None
            if time.monotonic() - started > CONVERT_TIMEOUT:
                proc.kill()
                proc.communicate()
                raise RuntimeError("ffmpeg took too long") from None
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output="", stderr=err)


def _encode(folder: Path, listing: str, meta: str, out: Path, book: dict, settings, stop=None) -> None:
    work = folder / ".narratarr-convert"
    work.mkdir(exist_ok=True)
    list_file, meta_file = work / "list.txt", work / "meta.txt"
    list_file.write_text(listing)
    meta_file.write_text(meta)
    cover = _cover(folder)
    try:
        _ffmpeg(_cmd(list_file, meta_file, cover, out, settings), stop)
        return
    except subprocess.CalledProcessError:
        if cover is None:
            raise
        # A download's cover.jpg is whatever the uploader put there, and ffmpeg refuses a file it
        # cannot decode. Losing the art is a shrug; losing the whole conversion is not.
        log.info("Book %s: cover art in the download is unusable, converting without it", book.get("id"))
        out.unlink(missing_ok=True)
        _ffmpeg(_cmd(list_file, meta_file, None, out, settings), stop)


def _prepare(folder: Path, files: list[Path], book: dict, settings, part: Path, stop=None) -> float:
    """Probe, build the lists and encode — all off the event loop, in one thread hop."""
    durations = [_duration(f, stop) for f in files]
    listing, meta = build_inputs(files, durations, book)
    _encode(folder, listing, meta, part, book, settings, stop)
    return sum(durations)


async def to_m4b(book: dict, folder: Path, settings: config.Settings, report=None, run=None) -> Path | None:
    """Convert `folder`'s MP3 tracks into one M4B beside them. None means "file them as they are".

    `run` is the caller's thread runner (`Worker._in_thread`), which tracks the work so a cancel or a
    shutdown can stop ffmpeg; without it this falls back to a plain thread.
    """
    if not settings.convert_mp3_to_m4b or not available():
        return None
    if book.get("kind") == "ebook" or book.get("source") == "local":
        # A local import is the user's own folder: converting it in place, or deleting from it, is
        # not this feature's business.
        return None
    if not needs_conversion(folder):
        return None

    run = run or (lambda fn, *a: asyncio.to_thread(fn, *a))
    files = media.audio_files(folder)
    out = folder / f"{_safe_title(book)}.m4b"
    part = out.with_suffix(".m4b.part")
    work = folder / ".narratarr-convert"
    aside_dirs: list[Path] = []
    if out.exists():
        log.info("Book %s: %s already exists, not converting", book.get("id"), out.name)
        return None

    try:
        if report:
            report(f"Converting {len(files)} tracks to M4B…")
        part.unlink(missing_ok=True)  # a leftover from a crash is never trusted
        expected = await run(_prepare, folder, files, book, settings, part)

        if not part.is_file() or part.stat().st_size == 0:
            raise RuntimeError("ffmpeg produced no file")
        try:
            actual = await run(_duration, part)
        except (subprocess.CalledProcessError, ValueError) as e:
            raise RuntimeError(f"the converted file is not readable audio: {e}") from None
        if abs(actual - expected) > max(expected * DURATION_TOLERANCE, DURATION_SLACK):
            raise RuntimeError(f"the converted file is {actual:.0f}s, the tracks add up to {expected:.0f}s")

        # Rename before tagging, so the tag writer sees a normal M4B. The tracks are moved aside
        # rather than deleted first: the tag writer walks the folder and would otherwise write its
        # tags through the hard links into the files the client is seeding. Moving keeps them
        # restorable until the M4B is tagged and verified.
        part.replace(out)
        kept: list[tuple[Path, Path]] = []
        if only_copy_here(files):
            # Outside the book folder, because the tag writer walks it recursively and would write
            # through the hard links into the files the client is still seeding.
            aside = Path(tempfile.mkdtemp(prefix="narratarr-aside-", dir=str(folder.parent)))
            aside_dirs.append(aside)
            for f in files:
                target = aside / f.name
                f.rename(target)
                kept.append((f, target))
        await run(tidy.write_tags, folder, book)
        if not kept:
            log.info("Book %s: keeping the MP3s, they are the only copy here", book.get("id"))

        log.info("Book %s: converted %d MP3s to %s", book.get("id"), len(files), out.name)
        return out
    except Exception as e:  # noqa: BLE001 - a failed conversion must never fail the download
        log.warning("Book %s: MP3 to M4B conversion failed, filing what arrived: %s", book.get("id"), e)
        part.unlink(missing_ok=True)
        # Put the tracks back before dropping the partial M4B, so the download is filed as it arrived.
        for original, aside in locals().get("kept", []):
            if aside.exists() and not original.exists():
                aside.rename(original)
        if all(f.is_file() for f in files):
            out.unlink(missing_ok=True)
        else:
            log.warning("Book %s: keeping %s, the MP3s are already gone", book.get("id"), out.name)
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)
        for aside in aside_dirs:
            shutil.rmtree(aside, ignore_errors=True)


def _safe_title(book: dict) -> str:
    from .worker import safe_name

    return safe_name(book.get("title") or "Untitled")
