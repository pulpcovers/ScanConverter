from __future__ import annotations

import io
import json
import math
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from contextlib import closing, contextmanager
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Generator, Iterator, Literal, Protocol

from PIL import Image, ImageOps, UnidentifiedImageError
from bs4 import BeautifulSoup
from markdown_it import MarkdownIt
from dictionary_utils import dictionary_entries, dictionary_key
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw
import rarfile
from spellchecker import SpellChecker
from archive_tools import ensure_seven_zip

# Skip all comments, even zero-length ones, to prevent rarfile's implicit extraction.
rarfile.RAR_MAX_COMMENT = -1

ROOT = Path(__file__).resolve().parent
WORKSPACES = ROOT / "workspaces"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff"}
MAX_PAGE_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024
MAX_PIXELS = 100_000_000
RAR_TIMEOUT_SECONDS = 120
RAR_TIMEOUT_BYTES_PER_SECOND = 2 * 1024 * 1024
PDF_DPI = 200
WORD = re.compile(r"(?<![A-Za-z])[A-Za-z]+(?:['\u2019][A-Za-z]+)*(?![A-Za-z])")
END_FRAGMENT = re.compile(r"(?<![A-Za-z])([A-Za-z]+)-\s*\Z")
START_FRAGMENT = re.compile(r"\s*([A-Za-z]+)(?![A-Za-z])")
POSSIBLE_BREAK = re.compile(r"-(?:\*{1,2}|_{1,2})?\s*\Z")


@dataclass(frozen=True)
class Inventory:
    pages: list[str]
    ignored: list[str]


@dataclass(frozen=True)
class ChapterCandidate:
    title: str
    raw_offset: int | None
    block_id: str
    automatic: bool = False


@dataclass(frozen=True)
class OcrResult:
    markdown: str
    raw: str
    removals: tuple[tuple[int, int], ...] = ()
    layout: str | None = None
    chapters: tuple[ChapterCandidate, ...] = ()


class OcrBackend(Protocol):
    def recognize(self, image: Image.Image, project: Path) -> OcrResult: ...


def natural_key(name: str) -> list[tuple[int, object]]:
    return [(1, int(part)) if part.isdigit() else (0, part.casefold())
            for part in re.split(r"(\d+)", name)]


def is_page_name(name: str) -> bool:
    """Return whether a source entry name is a page image rather than macOS metadata."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if not parts or any(part.casefold() == "__macosx" for part in parts[:-1]):
        return False
    # AppleDouble "._name" files carry Finder metadata, not image data.
    return not parts[-1].startswith("._") and PurePosixPath(parts[-1]).suffix.casefold() in IMAGE_EXTENSIONS


def validate_archive_name(name: str, seen: set[str]) -> None:
    posix = PurePosixPath(name.replace("\\", "/"))
    windows = PureWindowsPath(name)
    if (not name or "\x00" in name or posix.is_absolute() or windows.drive
            or ".." in posix.parts or "\\" in name):
        raise ValueError(f"Unsafe archive path: {name!r}")
    normalized = str(posix).casefold()
    if normalized in seen:
        raise ValueError(f"Duplicate or ambiguous archive path: {name}")
    seen.add(normalized)


def inspect_archive(path: Path) -> Inventory:
    if path.suffix.casefold() not in {".cbz", ".zip"}:
        raise ValueError("Select a CBZ or ZIP archive.")
    pages: list[str] = []
    ignored: list[str] = []
    seen: set[str] = set()
    total = 0
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            name = item.orig_filename
            validate_archive_name(name, seen)
            if item.flag_bits & 1:
                raise ValueError(f"Encrypted archive entry: {name}")
            if item.is_dir():
                continue
            total += item.file_size
            if total > MAX_ARCHIVE_BYTES or item.file_size > MAX_PAGE_BYTES:
                raise ValueError("Archive exceeds the supported uncompressed size limits.")
            if item.file_size > 1024 * 1024 and item.file_size > max(1, item.compress_size) * 200:
                raise ValueError(f"Suspicious compression ratio: {name}")
            if is_page_name(name):
                pages.append(name)
            else:
                ignored.append(name)
    if not pages:
        raise ValueError("The archive contains no supported page images.")
    pages.sort(key=lambda name: (natural_key(name), name))
    return Inventory(pages, ignored)


@contextmanager
def open_rar(path: Path) -> Generator[rarfile.RarFile, None, None]:
    def reject_volumes(item: rarfile.RarInfo) -> None:
        if ((item.type == rarfile.RAR_BLOCK_MAIN and item.flags & rarfile.RAR_MAIN_VOLUME)
                or (item.type == rarfile.RAR_BLOCK_FILE
                    and item.flags & (rarfile.RAR_FILE_SPLIT_BEFORE | rarfile.RAR_FILE_SPLIT_AFTER))):
            raise ValueError("Multipart RAR archives are not supported. Use a single-volume archive.")

    try:
        with rarfile.RarFile(path, errors="strict", part_only=True, info_callback=reject_volumes) as archive:
            if archive.needs_password():
                raise ValueError("Encrypted RAR archives are not supported. Use an unencrypted copy.")
            yield archive
    except rarfile.Error as exc:
        raise ValueError(f"Cannot read RAR archive (it may be damaged or incomplete): {exc}") from exc


def inspect_rar(path: Path) -> Inventory:
    pages: list[str] = []
    ignored: list[str] = []
    seen: set[str] = set()
    total = 0
    with open_rar(path) as archive:
        for item in archive.infolist():
            name = item.filename
            if b"\x00" in item.orig_filename:
                raise ValueError("Unsafe RAR archive path containing a null character.")
            validate_archive_name(name, seen)
            if item.is_symlink() or item.file_redir is not None:
                raise ValueError(f"Linked RAR entries are not supported: {name}")
            if item.is_dir():
                continue
            if not item.is_file():
                raise ValueError(f"Unsupported RAR entry: {name}")
            total += item.file_size
            if item.file_size > MAX_PAGE_BYTES or total > MAX_ARCHIVE_BYTES:
                raise ValueError("RAR archive exceeds the supported uncompressed size limits.")
            if item.file_size > 1024 * 1024 and item.file_size > max(1, item.compress_size) * 200:
                raise ValueError(f"Suspicious compression ratio: {name}")
            if is_page_name(name):
                pages.append(name)
            else:
                ignored.append(name)
    if not pages:
        raise ValueError("The RAR archive contains no supported page images.")
    pages.sort(key=lambda name: (natural_key(name), name))
    return Inventory(pages, ignored)


def convert_rar(source: Path, destination: Path, inventory: Inventory, extractor: Path) -> None:
    before = source.stat()
    if inspect_rar(source) != inventory:
        raise ValueError("The RAR source changed after preflight. Import it again.")
    with open_rar(source) as archive:
        entries = [item for item in archive.infolist() if item.is_file()]
    indexes = {name: index for index, name in enumerate(inventory.pages)}
    # A whole solid archive is decompressed once, so the deadline scales with its unpacked size.
    timeout = RAR_TIMEOUT_SECONDS + sum(item.file_size for item in entries) / RAR_TIMEOUT_BYTES_PER_SECOND
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="rar-pages-") as directory:
        staging = Path(directory)
        _extract_rar_entries(source, extractor, entries, indexes, staging, timeout)
        with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_STORED) as output:
            for name, index in indexes.items():
                with (staging / f"{index:06d}.page").open("rb") as page, output.open(name, "w") as stored:
                    shutil.copyfileobj(page, stored, 1024 * 1024)
    after = source.stat()
    if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or inspect_archive(destination).pages != inventory.pages):
        raise ValueError("The RAR source changed during import. Import it again.")


def _copy_rar_entry(stream: io.BufferedIOBase, item: rarfile.RarInfo, target: Path | None) -> str | None:
    """Read exactly one entry's declared bytes from the extractor stream; return a failure kind."""
    if item.CRC is not None:
        digest, expected = rarfile.CRC32Context(), item.CRC
    elif item.blake2sp_hash is not None:
        digest, expected = rarfile.Blake2SP(), item.blake2sp_hash
    else:
        digest, expected = None, None
    remaining = item.file_size
    page = target.open("xb") if target is not None else None
    try:
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                return "incomplete"
            remaining -= len(chunk)
            if digest is not None:
                digest.update(chunk)
            if page is not None:
                page.write(chunk)
    finally:
        if page is not None:
            page.close()
    if digest is not None and digest.digest() != expected:
        return "checksum"
    return None


def _extract_rar_entries(source: Path, extractor: Path, entries: list[rarfile.RarInfo],
                         indexes: dict[str, int], staging: Path, timeout: float) -> None:
    """Stream all file entries through one 7-Zip run, saving selected pages under index-based names."""
    current = entries[0].filename if entries else ""
    with tempfile.TemporaryFile(dir=staging) as errors:
        try:
            with subprocess.Popen(
                [str(extractor), "x", "-so", "-spd", "-sns-", "-y", "-p", "--", str(source.resolve())],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            ) as process:
                timed_out = threading.Event()

                def stop_extraction() -> None:
                    timed_out.set()
                    process.kill()

                timer = threading.Timer(timeout, stop_extraction)
                timer.start()
                try:
                    if process.stdout is None:
                        raise ValueError("The RAR extractor did not provide an output stream.")
                    problem = None
                    with process.stdout:
                        # 7-Zip writes entries in archive order; sizes and checksums detect any misalignment.
                        for item in entries:
                            current = item.filename
                            index = indexes.get(current)
                            problem = _copy_rar_entry(
                                process.stdout, item, None if index is None else staging / f"{index:06d}.page")
                            if problem is not None:
                                break
                        else:
                            if process.stdout.read(1):
                                problem = "extra"
                        if problem in {"checksum", "extra"}:
                            process.kill()
                    process.wait(timeout=timeout)
                    if timed_out.is_set():
                        raise ValueError(f"RAR extraction timed out while reading {current}.")
                    if problem == "checksum":
                        raise ValueError(f"Could not extract RAR page {current}: its data failed the checksum.")
                    if problem == "extra":
                        raise ValueError("Could not extract RAR pages: the extractor returned undeclared data.")
                    if process.returncode != 0:
                        errors.seek(0)
                        detail = errors.read(2000).decode("utf-8", errors="replace")
                        raise ValueError(f"Could not extract RAR page {current}: {detail}")
                    if problem == "incomplete":
                        raise ValueError(f"RAR page is incomplete: {current}")
                finally:
                    timer.cancel()
                    timer.join()
                    if process.poll() is None:
                        process.kill()
                        process.wait()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"Could not extract RAR page {current}: {exc}") from exc


def inspect_folder(path: Path) -> Inventory:
    pages: list[str] = []
    ignored: list[str] = []
    seen: set[str] = set()
    total = 0
    for entry in path.iterdir():
        if entry.is_symlink():
            raise ValueError(f"Linked entries are not supported in image folders: {entry.name}")
        if not entry.is_file() or not is_page_name(entry.name):
            ignored.append(entry.name)
            continue
        if entry.name.casefold() in seen:
            raise ValueError(f"Duplicate or ambiguous page name: {entry.name}")
        seen.add(entry.name.casefold())
        size = entry.stat().st_size
        total += size
        if size > MAX_PAGE_BYTES or total > MAX_ARCHIVE_BYTES:
            raise ValueError("Image folder exceeds the supported size limits.")
        pages.append(entry.name)
    if not pages:
        raise ValueError("The folder contains no supported page images. Subfolders are not imported.")
    pages.sort(key=lambda name: (natural_key(name), name))
    ignored.sort(key=lambda name: (natural_key(name), name))
    return Inventory(pages, ignored)


@contextmanager
def open_pdf(path: Path) -> Generator[pdfium.PdfDocument, None, None]:
    try:
        with closing(pdfium.PdfDocument(str(path))) as document:
            if pdfium_raw.FPDF_GetSecurityHandlerRevision(document) != -1:
                raise ValueError("Encrypted PDFs are not supported. Use an unencrypted copy.")
            yield document
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot read PDF (it may be damaged or encrypted): {exc}") from exc


def inspect_source(path: Path) -> Inventory:
    if path.is_dir():
        return inspect_folder(path)
    if path.suffix.casefold() in {".cbz", ".zip"}:
        return inspect_archive(path)
    if path.suffix.casefold() in {".rar", ".cbr"}:
        return inspect_rar(path)
    if path.suffix.casefold() == ".pdf":
        if path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError("PDF exceeds the supported size limit.")
        with open_pdf(path) as document:
            count = len(document)
        if not count:
            raise ValueError("The PDF contains no pages.")
        return Inventory([f"Page {number}" for number in range(1, count + 1)], [])
    raise ValueError("Select a PDF, CBZ, ZIP, RAR, CBR, or a folder of PNG, JPEG, or TIFF images.")


def project_source_path(project: Path, db: sqlite3.Connection) -> Path:
    kind = db.execute("SELECT value FROM metadata WHERE key = 'source_type'").fetchone()
    source_type = kind["value"] if kind is not None else "archive"
    if source_type not in {"archive", "pdf"}:
        raise ValueError(f"Unsupported project source type: {source_type}")
    path = project / ("source.pdf" if source_type == "pdf" else "source.cbz")
    if not path.is_file():
        raise ValueError(f"The project source copy is missing: {path.name}")
    return path


@contextmanager
def connect(project: Path) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(project / "project.sqlite3", timeout=30)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            yield db
    finally:
        db.close()


def require_legacy_editing(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'book_document'").fetchone():
        raise ValueError("This project uses the new book document; the legacy editor and export are unavailable.")


@contextmanager
def book_changes(project: Path) -> Iterator[sqlite3.Connection]:
    with connect(project) as db:
        ensure_chapter_tables(db)
        db.execute("BEGIN IMMEDIATE")
        require_legacy_editing(db)
        previous_conflicts = chapter_heading_conflicts(db)
        yield db
        # Existing conflicts may be repaired incrementally, but no new ones may commit.
        new_conflicts = chapter_heading_conflicts(db) - previous_conflicts
        if new_conflicts:
            number, _, _ = min(new_conflicts)
            raise ValueError(f"Page {number}: chapter headings overlap; reposition or remove a chapter.")
    try:
        save_book_markdown(project)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"Changes were saved, but book.md could not be updated: {exc}") from exc


def ensure_join_table(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_joins (
            left_page INTEGER PRIMARY KEY REFERENCES pages(number),
            right_page INTEGER NOT NULL UNIQUE REFERENCES pages(number),
            left_fragment TEXT NOT NULL,
            right_fragment TEXT NOT NULL,
            status TEXT NOT NULL,
            default_status TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS paragraph_boundaries (
            left_page INTEGER PRIMARY KEY REFERENCES pages(number),
            right_page INTEGER NOT NULL UNIQUE REFERENCES pages(number),
            decision TEXT NOT NULL CHECK(decision IN ('continue', 'separate')),
            left_edge TEXT NOT NULL,
            right_edge TEXT NOT NULL
        )
    """)


def ensure_chapter_tables(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_layout (
            page_number INTEGER PRIMARY KEY REFERENCES pages(number),
            layout_json TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS chapters (
            id INTEGER PRIMARY KEY,
            page_number INTEGER NOT NULL REFERENCES pages(number),
            raw_offset INTEGER,
            title TEXT NOT NULL,
            origin TEXT NOT NULL,
            status TEXT NOT NULL,
            default_status TEXT NOT NULL,
            block_id TEXT,
            UNIQUE(page_number, block_id)
        )
    """)


def ensure_suggestion_originals(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS suggestion_originals (
            suggestion_id INTEGER PRIMARY KEY REFERENCES suggestions(id) ON DELETE CASCADE,
            replacement TEXT NOT NULL
        )
    """)


def ensure_spelling_tables(db: sqlite3.Connection) -> None:
    columns = {row["name"] for row in db.execute("PRAGMA table_info(suggestions)")}
    if "no_replacement" not in columns:
        db.execute("ALTER TABLE suggestions ADD COLUMN no_replacement INTEGER NOT NULL DEFAULT 0")
    db.execute("""
        CREATE TABLE IF NOT EXISTS project_dictionary (
            key TEXT PRIMARY KEY, word TEXT NOT NULL
        )
    """)


def dictionary_words(db: sqlite3.Connection) -> dict[str, str]:
    return {row["key"]: row["word"] for row in db.execute(
        "SELECT key, word FROM project_dictionary ORDER BY word COLLATE NOCASE"
    )}


def save_dictionary(project: Path, words: list[str], expected: list[str] | None = None) -> None:
    entries = dictionary_entries(words)
    with connect(project) as db:
        ensure_spelling_tables(db)
        db.execute("BEGIN IMMEDIATE")
        require_legacy_editing(db)
        if expected is not None and dictionary_words(db) != {dictionary_key(word): word for word in expected}:
            raise ValueError("The project dictionary changed while editing; reopen it and try again.")
        db.execute("DELETE FROM project_dictionary")
        db.executemany("INSERT INTO project_dictionary (key, word) VALUES (?, ?)", entries.items())


def ensure_page_edit_tables(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_edits (
            id INTEGER PRIMARY KEY,
            page_number INTEGER NOT NULL REFERENCES pages(number)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_edit_changes (
            edit_id INTEGER NOT NULL REFERENCES page_edits(id) ON DELETE CASCADE,
            suggestion_id INTEGER NOT NULL UNIQUE REFERENCES suggestions(id) ON DELETE CASCADE,
            PRIMARY KEY (edit_id, suggestion_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_edit_superseded (
            edit_id INTEGER NOT NULL REFERENCES page_edits(id) ON DELETE CASCADE,
            suggestion_id INTEGER NOT NULL REFERENCES suggestions(id) ON DELETE CASCADE,
            previous_status TEXT NOT NULL,
            PRIMARY KEY (edit_id, suggestion_id)
        )
    """)


def safe_project_filename(name: str, max_length: int | None = None) -> str:
    folder_name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name).strip(" .")
    if max_length is not None:
        folder_name = folder_name[:max_length].rstrip(" .")
    if not folder_name:
        raise ValueError("Enter a project name with at least one usable character.")
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])",
                    folder_name.split(".", 1)[0].rstrip(" ")):
        folder_name = "_" + folder_name
    return folder_name


def create_project(source: Path, inventory: Inventory, first: int, last: int,
                   project_name: str | None = None, extractor: Path | None = None,
                   *, whole_book: bool = False) -> Path:
    if not 1 <= first <= last <= len(inventory.pages):
        raise ValueError("Invalid page range.")
    is_folder = source.is_dir()
    name = ((source.name if is_folder else source.stem) if project_name is None else project_name).strip()
    if not name or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Enter a project name without control characters.")
    folder_name = safe_project_filename(name, max_length=48)
    if not is_folder and source.suffix.casefold() in {".rar", ".cbr"} and extractor is None:
        # Resolve (and possibly download) 7-Zip before creating anything on disk.
        extractor = ensure_seven_zip(ROOT)
    WORKSPACES.mkdir(exist_ok=True)
    project = WORKSPACES / f"{folder_name}-{uuid.uuid4().hex}"
    project.mkdir()
    try:
        _populate_project(project, source, inventory, first, last, name, is_folder, extractor, whole_book)
    except BaseException:
        _discard_failed_workspace(project)
        raise
    return project


def _discard_failed_workspace(project: Path) -> None:
    """Remove a workspace that create_project made but could not finish."""
    for attempt in range(5):
        try:
            shutil.rmtree(project)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt == 4:
                # The original import error is more useful than the cleanup failure, so only report this one.
                print(f"Could not remove incomplete workspace {project}: {exc}", file=sys.stderr)
                return
            # Windows may briefly keep handles open (antivirus, indexer, just-closed archives).
            time.sleep(0.2 * (attempt + 1))


def _populate_project(project: Path, source: Path, inventory: Inventory, first: int, last: int,
                      name: str, is_folder: bool, extractor: Path | None, whole_book: bool) -> None:
    source_type = "pdf" if not is_folder and source.suffix.casefold() == ".pdf" else "archive"
    owned_source = project / ("source.pdf" if source_type == "pdf" else "source.cbz")
    if is_folder:
        if inspect_folder(source) != inventory:
            raise ValueError("Source changed during import. Import it again.")
        with zipfile.ZipFile(owned_source, "w", compression=zipfile.ZIP_STORED) as archive:
            for entry in inventory.pages:
                image_path = source / entry
                before = image_path.stat()
                if image_path.is_symlink() or image_path.parent != source:
                    raise ValueError(f"Invalid image folder entry: {entry}")
                archive.write(image_path, entry)
                after = image_path.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError(f"Image changed during import: {entry}. Import it again.")
        if inspect_folder(source) != inventory or inspect_archive(owned_source).pages != inventory.pages:
            raise ValueError("Source changed during import. Import it again.")
    elif source.suffix.casefold() in {".rar", ".cbr"}:
        convert_rar(source, owned_source, inventory, extractor if extractor is not None else ensure_seven_zip(ROOT))
    else:
        if source.suffix.casefold() not in {".cbz", ".zip", ".pdf"}:
            raise ValueError("Select a PDF, CBZ, ZIP, or image folder.")
        shutil.copyfile(source, owned_source)
        # Inspect the owned copy to guard against a source changing after preflight.
        if inspect_source(owned_source) != inventory:
            raise ValueError("Source changed during import. Import it again.")
    with connect(project) as db:
        db.executescript("""
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE pages (
                number INTEGER PRIMARY KEY, entry TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', raw_text TEXT,
                raw_response TEXT, error TEXT
            );
            CREATE TABLE suggestions (
                id INTEGER PRIMARY KEY, page_number INTEGER NOT NULL REFERENCES pages(number),
                start INTEGER NOT NULL, end INTEGER NOT NULL,
                original TEXT NOT NULL, replacement TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            );
        """)
        db.execute("INSERT INTO metadata VALUES ('source_name', ?)", (source.name,))
        db.execute("INSERT INTO metadata VALUES ('source_type', ?)", (source_type,))
        db.execute("INSERT INTO metadata VALUES ('project_name', ?)", (name,))
        if whole_book:
            db.execute("INSERT INTO metadata VALUES ('book_document_model', '1')")
            db.execute("INSERT INTO metadata VALUES ('book_document_first_page', ?)", (str(first),))
            db.execute("INSERT INTO metadata VALUES ('book_document_last_page', ?)", (str(last),))
        db.executemany("INSERT INTO pages (number, entry) VALUES (?, ?)",
                       [(n, inventory.pages[n - 1]) for n in range(first, last + 1)])
        ensure_join_table(db)
        ensure_chapter_tables(db)
        ensure_suggestion_originals(db)
        ensure_spelling_tables(db)
        ensure_page_edit_tables(db)


def eight_bit(image: Image.Image) -> Image.Image:
    """Scale 16-bit and 32-bit integer grayscale images to mode "L".

    Pillow's convert() clips these modes at 255 instead of scaling them, which turns most
    pixels white. The source bit depth is inferred from the value range so that 8-bit data
    stored in a 32-bit container keeps its values.
    """
    if image.mode != "I" and not image.mode.startswith("I;16"):
        return image
    wide = image.convert("I")
    low, high = wide.getextrema()
    if low >= 0 and high <= 255:
        return wide.convert("L")
    # point() truncates, so 0.5 is added to round to the nearest 8-bit value.
    if low >= 0 and high <= 65535:
        return wide.point(lambda value: value / 257 + 0.5).convert("L")
    if low >= 0:
        return wide.point(lambda value: value / 8421504.5 + 0.5).convert("L")
    # Negative values: map the full signed 32-bit range onto 0-255.
    return wide.point(lambda value: value / 16843009 + 128).convert("L")


def page_image(project: Path, entry: str) -> Image.Image:
    with connect(project) as db:
        source = project_source_path(project, db)
    if source.suffix == ".pdf":
        match = re.fullmatch(r"Page ([1-9][0-9]*)", entry)
        if match is None:
            raise ValueError(f"Invalid PDF page reference: {entry}")
        with open_pdf(source) as document:
            number = int(match.group(1))
            if number > len(document):
                raise ValueError(f"PDF page {number} is missing from the source copy.")
            with closing(document[number - 1]) as page:
                width, height = page.get_size()
                scale = PDF_DPI / 72
                if (not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0
                        or math.ceil(width * scale) * math.ceil(height * scale) > MAX_PIXELS):
                    raise ValueError("PDF page exceeds the supported dimensions or pixel limit.")
                with closing(page.render(scale=scale)) as bitmap:
                    return bitmap.to_pil().convert("RGB")
    with zipfile.ZipFile(source) as archive:
        if archive.getinfo(entry).file_size > MAX_PAGE_BYTES:
            raise ValueError("Page image exceeds the supported size limit.")
        with archive.open(entry) as page_file:
            data = page_file.read(MAX_PAGE_BYTES + 1)
        if len(data) > MAX_PAGE_BYTES:
            raise ValueError("Page image exceeds the supported size limit.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("Image exceeds the supported pixel limit.")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Multi-frame images are not supported. Split the frames into separate files.")
            image.load()
            return eight_bit(ImageOps.exif_transpose(image)).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Cannot read page image: {exc}") from exc


def candidates(text: str, checker: SpellChecker) -> list[tuple[int, int, str, str]]:
    found = []
    for match in WORD.finditer(text):
        original = match.group()
        normalized = original.replace("\u2019", "'")
        if not original.islower() or len(normalized.replace("'", "")) < 4:
            continue
        if normalized not in checker.unknown([normalized]):
            continue
        replacement = checker.correction(normalized)
        if (replacement and replacement != normalized
                and SequenceMatcher(None, normalized, replacement).ratio() >= 0.8):
            if "\u2019" in original:
                apostrophes = [char for char in original if char in "'\u2019"]
                parts = replacement.split("'")
                if len(parts) == len(apostrophes) + 1:
                    replacement = "".join(part + mark for part, mark in zip(parts, apostrophes)) + parts[-1]
                elif "'" not in original:
                    replacement = replacement.replace("'", "\u2019")
                else:
                    continue
            found.append((match.start(), match.end(), original, replacement))
    return found


def splits_apostrophe_word(text: str, start: int, end: int) -> bool:
    def letter(char: str) -> bool:
        return char.isascii() and char.isalpha()

    return (
        start > 1 and start < len(text) and text[start - 1] in "'\u2019"
        and letter(text[start - 2]) and letter(text[start])
    ) or (
        end > 0 and end + 1 < len(text) and text[end] in "'\u2019"
        and letter(text[end - 1]) and letter(text[end + 1])
    )


def process_page(project: Path, number: int, checker: SpellChecker, manager: OcrBackend,
                 spelling: Callable[[str], list[tuple[int, int, str, str | None]]] | None = None) -> None:
    with connect(project) as db:
        require_legacy_editing(db)
        ensure_join_table(db)
        ensure_chapter_tables(db)
        ensure_spelling_tables(db)
        page = db.execute("SELECT entry, status FROM pages WHERE number = ?", (number,)).fetchone()
    if page is None:
        raise ValueError(f"Page {number} does not exist.")
    if page["status"] == "complete":
        raise ValueError(f"Page {number} is already complete.")
    raw_response = None
    try:
        result = manager.recognize(page_image(project, page["entry"]), project)
        raw_response = result.raw
        text = result.markdown
        removals = result.removals
        previous_end = 0
        for start, end in removals:
            if start < previous_end or start >= end or end > len(text):
                raise ValueError("Invalid automatically removed text range.")
            previous_end = end
        if result.chapters and result.layout is None:
            raise ValueError("Chapter candidates require Marker layout data.")
        block_ids: set[str] = set()
        for chapter in result.chapters:
            if (not chapter.title.strip() or not chapter.block_id
                    or chapter.block_id in block_ids
                    or (chapter.raw_offset is not None
                        and not 0 <= chapter.raw_offset < len(text))):
                raise ValueError("Invalid Marker chapter candidate.")
            block_ids.add(chapter.block_id)
        proposals = [
            proposal for proposal in (spelling(text) if spelling is not None else candidates(text, checker))
            if not any(proposal[0] < end and start < proposal[1] for start, end in removals)
        ]
    except Exception as exc:
        with connect(project) as db:
            db.execute("BEGIN IMMEDIATE")
            require_legacy_editing(db)
            db.execute("UPDATE pages SET status = 'failed', raw_response = ?, error = ? WHERE number = ?",
                       (raw_response, f"{type(exc).__name__}: {exc}", number))
        return
    with book_changes(project) as db:
        db.execute("DELETE FROM suggestions WHERE page_number = ?", (number,))
        db.executemany(
            "INSERT INTO suggestions (page_number, start, end, original, replacement, no_replacement) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(number, start, end, original, replacement if replacement is not None else original,
              int(replacement is None)) for start, end, original, replacement in proposals],
        )
        db.executemany(
            "INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
            "VALUES (?, ?, ?, ?, '', 'accepted')",
            [(number, start, end, text[start:end]) for start, end in removals],
        )
        db.execute("UPDATE pages SET status = 'complete', raw_text = ?, raw_response = ?, error = NULL WHERE number = ?",
                   (text, result.raw, number))
        if result.layout is not None:
            db.execute("INSERT OR REPLACE INTO page_layout VALUES (?, ?)", (number, result.layout))
        for chapter in result.chapters:
            visible = (chapter.raw_offset is not None and not any(
                start <= chapter.raw_offset < end for start, end in removals
            ))
            status = "accepted" if chapter.automatic and visible else "pending"
            db.execute(
                "INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status, block_id) "
                "VALUES (?, ?, ?, 'marker', ?, ?, ?)",
                (number, chapter.raw_offset, chapter.title, status, status, chapter.block_id),
            )
        propose_boundary(db, number - 1, checker)
        propose_boundary(db, number, checker)


def recheck_page_spelling(project: Path, number: int,
                          spelling: Callable[[str], list[tuple[int, int, str, str | None]]]) -> None:
    with connect(project) as db:
        require_legacy_editing(db)
        ensure_spelling_tables(db)
        ensure_page_edit_tables(db)
        page = db.execute("SELECT status, raw_text FROM pages WHERE number = ?", (number,)).fetchone()
    if page is None or page["status"] != "complete" or page["raw_text"] is None:
        raise ValueError(f"Page {number} has no completed OCR text.")
    text = page["raw_text"]
    proposals = spelling(text)
    with connect(project) as db:
        db.execute("BEGIN IMMEDIATE")
        require_legacy_editing(db)
        current = db.execute("SELECT status, raw_text FROM pages WHERE number = ?", (number,)).fetchone()
        if current is None or current["status"] != "complete" or current["raw_text"] != text:
            raise ValueError(f"Page {number} changed while spelling was checked; retry.")
        db.execute(
            "DELETE FROM suggestions WHERE page_number = ? AND status = 'pending' "
            "AND NOT EXISTS (SELECT 1 FROM page_edit_changes e WHERE e.suggestion_id = suggestions.id)",
            (number,),
        )
        retained = db.execute(
            "SELECT * FROM suggestions WHERE page_number = ? ORDER BY start, end, id", (number,)
        ).fetchall()
        protected = [(row["start"], row["end"]) for row in retained]
        visible = reviewed_text(text, retained)
        applied = applied_spans(retained)
        for start, end, original, replacement in proposals:
            if not (0 <= start < end <= len(text)) or text[start:end] != original:
                raise ValueError(f"Invalid spelling span on page {number}.")
            if any(start < protected_end and protected_start < end
                   for protected_start, protected_end in protected):
                continue
            visible_start = visible_position(applied, start, True)
            visible_end = visible_position(applied, end, False)
            if (visible_start is None or visible_end is None or visible_start >= visible_end
                    or visible[visible_start:visible_end] != original):
                continue
            original_word = word_containing(text, start, end)
            if (original_word is not None
                    and word_containing(visible, visible_start, visible_end) != original_word):
                continue
            if any(row["status"] == "accepted" and row["start"] == row["end"]
                   and row["start"] in (start, end) for row in retained):
                continue
            db.execute(
                "INSERT INTO suggestions (page_number, start, end, original, replacement, no_replacement) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (number, start, end, original, replacement if replacement is not None else original,
                 int(replacement is None)),
            )
            protected.append((start, end))


def reviewed_text(raw_text: str, suggestions: list[sqlite3.Row]) -> str:
    chunks = []
    offset = 0
    for item in suggestions:
        if item["status"] != "accepted":
            continue
        start, end = item["start"], item["end"]
        if start < offset or raw_text[start:end] != item["original"]:
            raise ValueError("A suggestion no longer matches the original OCR text.")
        chunks.extend((raw_text[offset:start], item["replacement"]))
        offset = end
    chunks.append(raw_text[offset:])
    return "".join(chunks)


def set_decision(project: Path, suggestion_id: int, status: str) -> None:
    if status not in {"pending", "accepted", "rejected"}:
        raise ValueError("Invalid review decision.")
    with book_changes(project) as db:
        ensure_suggestion_originals(db)
        ensure_spelling_tables(db)
        ensure_page_edit_tables(db)
        current = db.execute(
            "SELECT s.status, EXISTS(SELECT 1 FROM page_edit_changes e WHERE e.suggestion_id = s.id) AS manual "
            "FROM suggestions s WHERE s.id = ?", (suggestion_id,)
        ).fetchone()
        if current is None:
            raise ValueError("The suggestion no longer exists.")
        if current["status"] == "superseded" or current["manual"]:
            raise ValueError("Use Undo page edit to restore this item.")
        if status == "accepted":
            suggestion = db.execute(
                "SELECT s.*, p.raw_text FROM suggestions s JOIN pages p ON p.number = s.page_number "
                "WHERE s.id = ?", (suggestion_id,)
            ).fetchone()
            if suggestion is None:
                raise ValueError("The suggestion no longer exists.")
            if suggestion["no_replacement"] and suggestion["replacement"] == suggestion["original"]:
                raise ValueError("No replacement was suggested; enter a correction before accepting.")
            if (suggestion["replacement"] and splits_apostrophe_word(
                    suggestion["raw_text"], suggestion["start"], suggestion["end"])):
                raise ValueError("This outdated suggestion splits a word at an apostrophe; reject or undo it.")
        if status == "pending":
            original = db.execute(
                "SELECT replacement FROM suggestion_originals WHERE suggestion_id = ?", (suggestion_id,)
            ).fetchone()
            if original is not None:
                db.execute("UPDATE suggestions SET replacement = ? WHERE id = ?",
                           (original["replacement"], suggestion_id))
                db.execute("DELETE FROM suggestion_originals WHERE suggestion_id = ?", (suggestion_id,))
        cursor = db.execute("UPDATE suggestions SET status = ? WHERE id = ?", (status, suggestion_id))
        if cursor.rowcount != 1:
            raise ValueError("The suggestion no longer exists.")


def set_custom_correction(project: Path, suggestion_id: int, replacement: str) -> None:
    if not replacement.strip() or any(ord(char) < 32 or ord(char) == 127 for char in replacement):
        raise ValueError("Enter a nonempty correction without control characters.")
    with book_changes(project) as db:
        ensure_suggestion_originals(db)
        ensure_page_edit_tables(db)
        suggestion = db.execute(
            "SELECT s.*, p.raw_text, p.status AS page_status, "
            "EXISTS(SELECT 1 FROM page_edit_changes e WHERE e.suggestion_id = s.id) AS manual "
            "FROM suggestions s "
            "JOIN pages p ON p.number = s.page_number "
            "WHERE s.id = ?", (suggestion_id,)
        ).fetchone()
        if suggestion is None:
            raise ValueError("The suggestion no longer exists.")
        if suggestion["status"] == "superseded" or suggestion["manual"]:
            raise ValueError("Use Undo page edit to restore this item.")
        if not suggestion["replacement"]:
            raise ValueError("Select a spelling suggestion, not an automatic removal.")
        raw = suggestion["raw_text"]
        start, end = suggestion["start"], suggestion["end"]
        if suggestion["page_status"] != "complete" or raw is None or raw[start:end] != suggestion["original"]:
            raise ValueError("The suggestion no longer matches the original OCR text.")
        if splits_apostrophe_word(raw, start, end):
            raise ValueError("This outdated suggestion splits a word at an apostrophe; reject or undo it.")
        db.execute(
            "INSERT INTO suggestion_originals (suggestion_id, replacement) VALUES (?, ?) "
            "ON CONFLICT(suggestion_id) DO NOTHING",
            (suggestion_id, suggestion["replacement"]),
        )
        db.execute("UPDATE suggestions SET replacement = ?, status = 'accepted' WHERE id = ?",
                   (replacement, suggestion_id))


def page_text(db: sqlite3.Connection, number: int) -> str | None:
    page = db.execute("SELECT status, raw_text FROM pages WHERE number = ?", (number,)).fetchone()
    if page is None or page["status"] != "complete":
        return None
    suggestions = db.execute(
        "SELECT * FROM suggestions WHERE page_number = ? ORDER BY start, end, id", (number,)
    ).fetchall()
    return reviewed_text(page["raw_text"], suggestions)


def chapter_position(db: sqlite3.Connection, chapter: sqlite3.Row) -> int | None:
    page = db.execute("SELECT status, raw_text FROM pages WHERE number = ?",
                      (chapter["page_number"],)).fetchone()
    if page is None or page["status"] != "complete" or chapter["raw_offset"] is None:
        return None
    raw = page["raw_text"]
    offset = chapter["raw_offset"]
    if not 0 <= offset <= len(raw):
        return None
    suggestions = db.execute(
        "SELECT * FROM suggestions WHERE page_number = ? ORDER BY start, end, id",
        (chapter["page_number"],),
    ).fetchall()
    reviewed_text(raw, suggestions)
    raw_cursor = reviewed_cursor = 0
    for item in suggestions:
        if item["status"] != "accepted":
            continue
        start, end = item["start"], item["end"]
        if offset < start:
            return reviewed_cursor + offset - raw_cursor
        reviewed_cursor += start - raw_cursor
        if offset == start == end and item["replacement"]:
            return None
        if offset == start and item["replacement"]:
            return reviewed_cursor
        if offset < end:
            return None
        reviewed_cursor += len(item["replacement"])
        raw_cursor = end
    return reviewed_cursor + offset - raw_cursor


def raw_position(raw: str, suggestions: list[sqlite3.Row], position: int) -> int:
    text = reviewed_text(raw, suggestions)
    if not 0 <= position <= len(text):
        raise ValueError("The selected text position is invalid.")
    raw_cursor = reviewed_cursor = 0
    for item in suggestions:
        if item["status"] != "accepted":
            continue
        start, end = item["start"], item["end"]
        before = reviewed_cursor + start - raw_cursor
        if position < before:
            return raw_cursor + position - reviewed_cursor
        after = before + len(item["replacement"])
        if position == before and after > before:
            return start
        if position < after:
            raise ValueError("Place the break before or after a corrected word, not inside it.")
        raw_cursor, reviewed_cursor = end, after
    return raw_cursor + position - reviewed_cursor


@dataclass(frozen=True)
class AppliedSpan:
    suggestion: sqlite3.Row
    start: int
    end: int


def applied_spans(suggestions: list[sqlite3.Row]) -> list[AppliedSpan]:
    spans = []
    raw_cursor = visible_cursor = 0
    for item in suggestions:
        if item["status"] != "accepted":
            continue
        visible_cursor += item["start"] - raw_cursor
        start = visible_cursor
        visible_cursor += len(item["replacement"])
        spans.append(AppliedSpan(item, start, visible_cursor))
        raw_cursor = item["end"]
    return spans


def visible_position(spans: list[AppliedSpan], position: int, after_insertions: bool) -> int | None:
    raw_cursor = visible_cursor = 0
    for span in spans:
        start, end = span.suggestion["start"], span.suggestion["end"]
        if position < start:
            return visible_cursor + position - raw_cursor
        if position == start:
            if start != end or not after_insertions:
                return span.start
        elif position < end:
            return None
        raw_cursor, visible_cursor = end, span.end
    return visible_cursor + position - raw_cursor


def word_containing(text: str, start: int, end: int) -> str | None:
    if start == end:
        return None
    return next((match.group() for match in WORD.finditer(text)
                 if match.start() <= start and end <= match.end()), None)


def save_page_edit(project: Path, number: int, expected: str, edited: str) -> bool:
    with book_changes(project) as db:
        ensure_page_edit_tables(db)
        page = db.execute("SELECT status, raw_text FROM pages WHERE number = ?", (number,)).fetchone()
        if page is None or page["status"] != "complete" or page["raw_text"] is None:
            raise ValueError("Select a processed page.")
        raw = page["raw_text"]
        suggestions = db.execute(
            "SELECT * FROM suggestions WHERE page_number = ? ORDER BY start, end, id", (number,)
        ).fetchall()
        current = reviewed_text(raw, suggestions)
        if current != expected:
            raise ValueError("The page changed while editing. Cancel and reopen it before saving.")
        if current == edited:
            return False
        spans = applied_spans(suggestions)
        span_by_id = {span.suggestion["id"]: span for span in spans}
        manual_ids = {row[0] for row in db.execute(
            "SELECT c.suggestion_id FROM page_edit_changes c JOIN page_edits e ON e.id = c.edit_id "
            "WHERE e.page_number = ?", (number,)
        )}
        opcodes = SequenceMatcher(None, current, edited, autojunk=False).get_opcodes()
        changes = [(a, b, c, d) for tag, a, b, c, d in opcodes if tag != "equal"]
        ranges = [(a, b) for a, b, _, _ in changes]
        superseded: set[int] = set()

        # A punctuation edit can change neighboring words without touching their spans.
        for item in suggestions:
            if item["status"] == "superseded" or item["id"] in manual_ids or not item["replacement"]:
                continue
            span = span_by_id.get(item["id"])
            if span is not None:
                start, end = span.start, span.end
            else:
                start = visible_position(spans, item["start"], True)
                end = visible_position(spans, item["end"], False)
            if start is None or end is None or start >= end:
                superseded.add(item["id"])
                continue
            equal = next(((a, c) for tag, a, b, c, _ in opcodes
                          if tag == "equal" and a <= start and end <= b), None)
            if equal is None:
                superseded.add(item["id"])
            else:
                new_start = equal[1] + start - equal[0]
                new_end = new_start + end - start
                old_word = word_containing(current, start, end)
                if old_word is not None and word_containing(edited, new_start, new_end) != old_word:
                    superseded.add(item["id"])
            if item["id"] in superseded and span is not None:
                ranges.append((span.start, span.end))

        # Existing replacements must be covered whole when a new edit crosses them.
        while True:
            expanded = []
            for start, end in ranges:
                for span in spans:
                    if span.start < start < span.end:
                        start = span.start
                    if span.start < end < span.end:
                        end = span.end
                    if (span.suggestion["start"] == span.suggestion["end"]
                            and (start == end == span.start or start == end == span.end)):
                        start, end = span.start, span.end
                expanded.append((start, end))
            merged: list[tuple[int, int]] = []
            for start, end in sorted(expanded):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
                else:
                    merged.append((start, end))
            if merged == ranges:
                break
            ranges = merged

        patches = []
        for start, end in ranges:
            raw_start = raw_position(raw, suggestions, start)
            raw_end = raw_position(raw, suggestions, end)
            chunks = []
            cursor = start
            for a, b, c, d in changes:
                if start <= a and b <= end:
                    chunks.extend((current[cursor:a], edited[c:d]))
                    cursor = b
            chunks.append(current[cursor:end])
            patches.append((raw_start, raw_end, "".join(chunks)))
            for item in suggestions:
                if item["status"] == "superseded":
                    continue
                overlaps = item["start"] < raw_end and raw_start < item["end"]
                span = span_by_id.get(item["id"])
                covered_insertion = (span is not None and item["start"] == item["end"]
                                     and start <= span.start and span.end <= end)
                if overlaps or covered_insertion:
                    superseded.add(item["id"])

        edit_id = db.execute("INSERT INTO page_edits (page_number) VALUES (?)", (number,)).lastrowid
        if edit_id is None:
            raise sqlite3.DatabaseError("Could not save the page edit.")
        for item in suggestions:
            if item["id"] in superseded:
                db.execute("INSERT INTO page_edit_superseded VALUES (?, ?, ?)",
                           (edit_id, item["id"], item["status"]))
                db.execute("UPDATE suggestions SET status = 'superseded' WHERE id = ?", (item["id"],))
        for start, end, replacement in patches:
            suggestion_id = db.execute(
                "INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                "VALUES (?, ?, ?, ?, ?, 'accepted')",
                (number, start, end, raw[start:end], replacement),
            ).lastrowid
            if suggestion_id is None:
                raise sqlite3.DatabaseError("Could not save the page edit.")
            db.execute("INSERT INTO page_edit_changes VALUES (?, ?)", (edit_id, suggestion_id))
        if page_text(db, number) != edited:
            raise ValueError("The edit could not be mapped safely; no changes were saved.")
        return True


def undo_page_edit(project: Path, number: int) -> None:
    with book_changes(project) as db:
        ensure_page_edit_tables(db)
        edit = db.execute("SELECT id FROM page_edits WHERE page_number = ? ORDER BY id DESC LIMIT 1",
                          (number,)).fetchone()
        if edit is None:
            raise ValueError("This page has no saved edit to undo.")
        edit_id = edit["id"]
        affected = db.execute(
            "SELECT s.id, s.status, x.previous_status FROM page_edit_superseded x "
            "JOIN suggestions s ON s.id = x.suggestion_id WHERE x.edit_id = ?", (edit_id,)
        ).fetchall()
        if any(item["status"] != "superseded" for item in affected):
            raise ValueError("A superseded suggestion changed; this edit cannot be undone safely.")
        changes = db.execute("SELECT suggestion_id FROM page_edit_changes WHERE edit_id = ?", (edit_id,)).fetchall()
        for change in changes:
            db.execute("DELETE FROM suggestions WHERE id = ?", (change["suggestion_id"],))
        for item in affected:
            db.execute("UPDATE suggestions SET status = ? WHERE id = ?", (item["previous_status"], item["id"]))
        db.execute("DELETE FROM page_edits WHERE id = ?", (edit_id,))
        page_text(db, number)


def add_chapter(project: Path, number: int, position: int, title: str,
                chapter_id: int | None = None) -> int:
    title = title.strip()
    if not title:
        raise ValueError("Enter a chapter label.")
    with book_changes(project) as db:
        ensure_chapter_tables(db)
        page = db.execute("SELECT status, raw_text FROM pages WHERE number = ?", (number,)).fetchone()
        if page is None or page["status"] != "complete":
            raise ValueError("Select a processed page.")
        suggestions = db.execute(
            "SELECT * FROM suggestions WHERE page_number = ? ORDER BY start, end, id", (number,)
        ).fetchall()
        offset = raw_position(page["raw_text"], suggestions, position)
        if any(item["status"] == "accepted" and item["start"] == item["end"] == offset
               and item["replacement"] for item in suggestions):
            raise ValueError("A chapter break cannot be mapped at this insertion; use another position or undo the edit.")
        existing = db.execute(
            "SELECT id FROM chapters WHERE page_number = ? AND raw_offset = ? AND id != ?",
            (number, offset, chapter_id if chapter_id is not None else -1),
        ).fetchone()
        if existing:
            raise ValueError("A chapter entry already exists at this position.")
        if chapter_id is None:
            cursor = db.execute(
                "INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status) "
                "VALUES (?, ?, ?, 'manual', 'accepted', 'accepted')",
                (number, offset, title),
            )
            chapter_id = cursor.lastrowid
            if chapter_id is None:
                raise sqlite3.DatabaseError("Could not save the chapter entry.")
            return chapter_id
        cursor = db.execute(
            "UPDATE chapters SET raw_offset = ?, title = ? WHERE id = ? AND page_number = ?",
            (offset, title, chapter_id, number),
        )
        if cursor.rowcount != 1:
            raise ValueError("Select the candidate's source page before placing it.")
        return chapter_id


def set_chapter_decision(project: Path, chapter_id: int, status: str) -> None:
    if status not in {"accepted", "rejected"}:
        raise ValueError("Invalid chapter decision.")
    with book_changes(project) as db:
        ensure_chapter_tables(db)
        chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
        if chapter is None:
            raise ValueError("The chapter entry no longer exists.")
        if status == "accepted" and chapter_position(db, chapter) is None:
            raise ValueError("Place this chapter at a visible text position before accepting it.")
        db.execute("UPDATE chapters SET status = ? WHERE id = ?", (status, chapter_id))


def rename_chapter(project: Path, chapter_id: int, title: str) -> None:
    title = title.strip()
    if not title:
        raise ValueError("Enter a chapter label.")
    with book_changes(project) as db:
        ensure_chapter_tables(db)
        cursor = db.execute("UPDATE chapters SET title = ? WHERE id = ?", (title, chapter_id))
        if cursor.rowcount != 1:
            raise ValueError("The chapter entry no longer exists.")


def remove_chapter(project: Path, chapter_id: int) -> None:
    with book_changes(project) as db:
        ensure_chapter_tables(db)
        cursor = db.execute("DELETE FROM chapters WHERE id = ?", (chapter_id,))
        if cursor.rowcount != 1:
            raise ValueError("The chapter entry no longer exists.")


def boundary_fragments(left: str, right: str) -> tuple[str, str] | None:
    end = END_FRAGMENT.search(left)
    start = START_FRAGMENT.match(right)
    if end is None or start is None:
        return None
    before = left[end.start(1) - 1] if end.start(1) else ""
    after = right[start.end(1)] if start.end(1) < len(right) else ""
    if any(char and (char.isalpha() or unicodedata.category(char).startswith("M"))
           for char in (before, after)):
        return None
    return end.group(1), start.group(1)


def is_automatic_join_candidate(first: str, second: str) -> bool:
    return len(first) >= 2 and len(second) >= 2 and first.islower() and second.islower()


def propose_boundary(db: sqlite3.Connection, left_page: int, checker: SpellChecker) -> None:
    if db.execute("SELECT 1 FROM page_joins WHERE left_page = ?", (left_page,)).fetchone():
        return
    left = page_text(db, left_page)
    right = page_text(db, left_page + 1)
    if left is None or right is None:
        return
    fragments = boundary_fragments(left, right)
    if fragments is None:
        return
    first, second = fragments
    automatic = False
    if is_automatic_join_candidate(first, second):
        joined = first + second
        unknown = checker.unknown([first, second, joined])
        automatic = first in unknown and second in unknown and joined not in unknown
    status = "accepted" if automatic else "pending"
    db.execute(
        "INSERT INTO page_joins VALUES (?, ?, ?, ?, ?, ?)",
        (left_page, left_page + 1, first, second, status, status),
    )


def backfill_reviewable_boundaries(db: sqlite3.Connection) -> None:
    require_legacy_editing(db)
    boundaries = db.execute(
        "SELECT l.number FROM pages l JOIN pages r ON r.number = l.number + 1 "
        "LEFT JOIN page_joins j ON j.left_page = l.number "
        "WHERE l.status = 'complete' AND r.status = 'complete' AND j.left_page IS NULL "
        "ORDER BY l.number"
    ).fetchall()
    for boundary in boundaries:
        number = boundary["number"]
        left, right = page_text(db, number), page_text(db, number + 1)
        if left is None or right is None:
            raise ValueError(f"Pages {number}-{number + 1} have no completed text.")
        fragments = boundary_fragments(left, right)
        if fragments is None or is_automatic_join_candidate(*fragments):
            continue
        db.execute(
            "INSERT INTO page_joins VALUES (?, ?, ?, ?, 'pending', 'pending') "
            "ON CONFLICT(left_page) DO NOTHING",
            (number, number + 1, *fragments),
        )


def join_is_current(db: sqlite3.Connection, join: sqlite3.Row) -> bool:
    left = page_text(db, join["left_page"])
    right = page_text(db, join["right_page"])
    return (left is not None and right is not None
            and boundary_fragments(left, right) == (join["left_fragment"], join["right_fragment"]))


def set_join_decision(project: Path, left_page: int, status: str) -> None:
    if status not in {"pending", "accepted", "rejected"}:
        raise ValueError("Invalid page-boundary decision.")
    with book_changes(project) as db:
        ensure_join_table(db)
        join = db.execute("SELECT * FROM page_joins WHERE left_page = ?", (left_page,)).fetchone()
        if join is None:
            raise ValueError("The page-boundary suggestion no longer exists.")
        if status == "pending":
            status = join["default_status"]
        if status == "accepted" and not join_is_current(db, join):
            raise ValueError("The page-boundary text changed; this join cannot be applied.")
        db.execute("UPDATE page_joins SET status = ? WHERE left_page = ?", (status, left_page))


def paragraph_edges(left: str, right: str) -> tuple[str, str]:
    return left[-512:], right[:512]


def paragraph_boundary_current(db: sqlite3.Connection, boundary: sqlite3.Row) -> bool:
    left = page_text(db, boundary["left_page"])
    right = page_text(db, boundary["right_page"])
    return (left is not None and right is not None
            and paragraph_edges(left, right) == (boundary["left_edge"], boundary["right_edge"]))


def paragraph_continue_problem(db: sqlite3.Connection, left_page: int) -> str | None:
    left, right = page_text(db, left_page), page_text(db, left_page + 1)
    if left is None or right is None:
        return "Both adjacent pages must be processed."
    if not ordinary_paragraph_edges(left, right):
        return "Only ordinary text paragraphs can be continued across pages."
    for chapter in db.execute(
        "SELECT * FROM chapters WHERE status != 'rejected' AND page_number IN (?, ?)",
        (left_page, left_page + 1),
    ):
        position = chapter_position(db, chapter)
        if (position is None or chapter["page_number"] == left_page and not left[position:].strip()
                or chapter["page_number"] == left_page + 1 and not right[:position].strip()):
            return "A chapter boundary prevents paragraph continuation; review the chapter first."
    join = db.execute("SELECT * FROM page_joins WHERE left_page = ?", (left_page,)).fetchone()
    if join is not None and join["status"] != "rejected":
        if not join_is_current(db, join) or join["status"] == "pending":
            return "Resolve the pending or stale word join before continuing the paragraph."
    return None


def set_paragraph_decision(project: Path, left_page: int, decision: str) -> None:
    if decision not in {"auto", "continue", "separate"}:
        raise ValueError("Invalid paragraph-boundary decision.")
    with book_changes(project) as db:
        ensure_join_table(db)
        left, right = page_text(db, left_page), page_text(db, left_page + 1)
        if left is None or right is None:
            raise ValueError("Both adjacent pages must be processed.")
        if decision == "auto":
            db.execute("DELETE FROM paragraph_boundaries WHERE left_page = ?", (left_page,))
        else:
            if decision == "continue":
                problem = paragraph_continue_problem(db, left_page)
                if problem:
                    raise ValueError(problem)
            left_edge, right_edge = paragraph_edges(left, right)
            db.execute(
                "INSERT INTO paragraph_boundaries VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(left_page) DO UPDATE SET decision=excluded.decision, "
                "left_edge=excluded.left_edge, right_edge=excluded.right_edge",
                (left_page, left_page + 1, decision, left_edge, right_edge),
            )


def chapter_heading(text: str, position: int, title: str) -> tuple[int, int, str]:
    label = " ".join(title.split())
    start = end = position
    heading = re.sub(r"([\\`*_{}\[\]<>#!|&])", r"\\\1", label)
    line_start = text.rfind("\n", 0, position) + 1
    line_end = text.find("\n", position)
    if line_end == -1:
        line_end = len(text)
    prefix = text[line_start:position]
    if not prefix.strip() or re.fullmatch(r" {0,3}#{1,6}[ \t]+", prefix):
        line = text[line_start:line_end].strip()
        line = re.sub(r"^#{1,6}(?:[ \t]+|$)", "", line)
        line = re.sub(r"[ \t]+#+[ \t]*$", "", line).strip()
        tokens = MarkdownIt().parseInline(line)
        visible = "".join(
            child.content
            for token in tokens for child in token.children or []
            if child.type in {"text", "code_inline"}
        )
        if " ".join(visible.split()) == label:
            start, end, heading = line_start, line_end, line
            line_number = text.count("\n", 0, line_start)
            setext = any(
                block.type == "heading_open" and block.markup in {"=", "-"}
                and block.map == [line_number, line_number + 2]
                for block in MarkdownIt().parse(text)
            )
            if setext:
                underline_end = text.find("\n", end + 1)
                if underline_end == -1:
                    underline_end = len(text)
                end = underline_end
    before = text[:start]
    after = text[end:]
    leading = "" if not before or before.endswith("\n\n") else "\n" if before.endswith("\n") else "\n\n"
    trailing = "" if not after or after.startswith("\n\n") else "\n" if after.startswith("\n") else "\n\n"
    return start, end, leading + "# " + heading + trailing


def heading_overlaps(patches: list[tuple[int, int, int]]) -> set[tuple[int, int]]:
    """Return conflicting chapter IDs for (ID, reviewed start, reviewed end) patches."""
    return {
        (min(first_id, second_id), max(first_id, second_id))
        for index, (first_id, first_start, first_end) in enumerate(patches)
        for second_id, second_start, second_end in patches[index + 1:]
        if first_end > second_start and second_end > first_start
    }


def chapter_heading_conflicts(db: sqlite3.Connection) -> set[tuple[int, int, int]]:
    conflicts: set[tuple[int, int, int]] = set()
    pages = db.execute(
        "SELECT DISTINCT c.page_number FROM chapters c JOIN pages p ON p.number = c.page_number "
        "WHERE c.status = 'accepted' AND p.status = 'complete'"
    ).fetchall()
    for page in pages:
        number = page["page_number"]
        text = page_text(db, number)
        if text is None:
            raise ValueError(f"Page {number} has no completed text.")
        patches: list[tuple[int, int, int]] = []
        for chapter in db.execute("SELECT * FROM chapters WHERE page_number = ? AND status = 'accepted'", (number,)):
            position = chapter_position(db, chapter)
            if position is not None:
                start, end, _ = chapter_heading(text, position, chapter["title"])
                patches.append((chapter["id"], start, end))
        conflicts.update((number, first, second) for first, second in heading_overlaps(patches))
    return conflicts


def continues_quotation(left: str, right: str) -> bool:
    """Require an unfinished double-quoted passage and its close in the next paragraph."""
    if not right or not right[0].isalpha():
        return False
    quotes = {'"': '"', "\u201c": "\u201d"}
    expected_close = None
    for index, character in enumerate(left):
        if expected_close is not None:
            if character == expected_close:
                expected_close = None
        elif (character in quotes and (index == 0 or not left[index - 1].isalnum())
              and index + 1 < len(left) and not left[index + 1].isspace()):
            expected_close = quotes[character]
    if expected_close is not None:
        for character in right:
            if character == expected_close:
                return True
            if character in quotes:
                return False
    return False


def ordinary_paragraph_edges(left: str, right: str) -> bool:
    parser = MarkdownIt("commonmark").enable("table")
    left_blocks, right_blocks = parser.parse(left), parser.parse(right)
    if (len(left_blocks) < 3 or len(right_blocks) < 3
            or left_blocks[-1].type != "paragraph_close" or left_blocks[-1].level != 0
            or right_blocks[0].type != "paragraph_open" or right_blocks[0].level != 0):
        return False
    children = (left_blocks[-2].children or []) + (right_blocks[1].children or [])
    return not any(token.type in {"image", "html_inline", "hardbreak"} for token in children)


def layout_allows_paragraph(db: sqlite3.Connection, number: int, text: str, last: bool) -> bool:
    """Use a confidently matched saved edge block to protect non-prose structures."""
    row = db.execute("SELECT layout_json FROM page_layout WHERE page_number = ?", (number,)).fetchone()
    if row is None:
        return True
    layout = json.loads(row["layout_json"])
    pages = layout.get("children", [])
    if not pages:
        return True
    blocks = [block for page in pages for block in (page.get("children") or [])
              if block.get("block_type") not in {"PageHeader", "PageFooter"}]
    if not blocks:
        return True
    tokens = MarkdownIt("commonmark").parse(text)
    inline = next((token for token in (reversed(tokens) if last else tokens)
                   if token.type == "inline"), None)
    if inline is None:
        return False
    normalize = lambda value: " ".join(value.split())
    edge_text = normalize("".join(child.content for child in inline.children or []
                                  if child.type in {"text", "code_inline"}))
    matches = [
        block for block in blocks
        if edge_text and normalize(BeautifulSoup(block.get("html", ""), "html.parser").get_text(" ", strip=True))
        == edge_text
    ]
    if len(matches) != 1:
        return True
    block = matches[0]
    if block.get("block_type") not in {"Text", "TextInlineMath"}:
        return False
    bbox = block.get("bbox")
    if (not isinstance(bbox, list) or len(bbox) != 4
            or not all(isinstance(value, (int, float)) for value in bbox)):
        return True
    for other in blocks:
        other_bbox = other.get("bbox")
        if (other.get("block_type") in {"Text", "TextInlineMath"}
                or not isinstance(other_bbox, list) or len(other_bbox) != 4
                or not all(isinstance(value, (int, float)) for value in other_bbox)):
            continue
        if (last and other_bbox[1] >= bbox[3]) or (not last and other_bbox[3] <= bbox[1]):
            return False
    return True


def detected_first_line_indent(db: sqlite3.Connection, number: int, text: str) -> bool:
    row = db.execute("SELECT layout_json FROM page_layout WHERE page_number = ?", (number,)).fetchone()
    if row is None:
        return False
    layout = json.loads(row["layout_json"])
    indent = layout.get("scanconverter_first_line_indent")
    if not isinstance(indent, dict) or not isinstance(indent.get("block_id"), str):
        return False
    blocks = [block for page in layout.get("children", []) for block in (page.get("children") or [])
              if block.get("block_type") not in {"PageHeader", "PageFooter"}]
    if (not blocks or blocks[0].get("block_type") != "Text"
            or blocks[0].get("id") != indent["block_id"]):
        return False
    tokens = MarkdownIt("commonmark").parse(text)
    if len(tokens) < 3 or tokens[0].type != "paragraph_open" or tokens[1].type != "inline":
        return False
    normalize = lambda value: " ".join(value.split())
    edge = normalize("".join(child.content for child in tokens[1].children or []
                             if child.type in {"text", "code_inline"}))
    original = normalize(BeautifulSoup(blocks[0].get("html", ""), "html.parser").get_text(" ", strip=True))
    return bool(edge and edge == original)


def continues_paragraph(left: str, right: str) -> bool:
    if (re.search(r"\n[ \t]*\n[ \t]*\Z|(?: {2,}|\\)\r?\n?[ \t]*\Z", left)
            or re.match(r"[ \t]*\r?\n[ \t]*\r?\n", right)):
        return False
    if not ordinary_paragraph_edges(left, right):
        return False
    parser = MarkdownIt("commonmark").enable("table")
    left_blocks, right_blocks = parser.parse(left), parser.parse(right)
    left_children = left_blocks[-2].children or []
    right_children = right_blocks[1].children or []
    left_prose = "".join(token.content for token in left_children if token.type in {"text", "code_inline"})
    right_prose = "".join(token.content for token in right_children if token.type in {"text", "code_inline"})
    ending = left_prose.rstrip().rstrip("\"'\u2019\u201d)]}")
    beginning = right_prose.lstrip()
    if (not any(token.type == "code_inline" for token in left_children + right_children)
            and continues_quotation(left_prose, beginning)):
        return True
    return bool(ending and beginning and beginning[0].islower()
                and (ending[-1].isalnum() or ending[-1] in ",;"))


def chapter_boundary_at(left_number: int, left: str | None, right: str,
                        positions: dict[int, list[tuple[int, str, str]]],
                        uncertain_pages: set[int]) -> bool:
    right_number = left_number + 1
    return (
        left_number in uncertain_pages or right_number in uncertain_pages
        or (left is not None and any(
            not left[position:].strip() for position, _, _ in positions.get(left_number, [])
        ))
        or any(not right[:position].strip() for position, _, _ in positions.get(right_number, []))
    )


def resolve_paragraph_boundary(db: sqlite3.Connection, left_number: int, left: str | None, right: str,
                               chapter_boundary: bool, join: sqlite3.Row | None,
                               boundary: sqlite3.Row | None) -> tuple[Literal["word", "continue", "separate"], list[str]]:
    right_number = left_number + 1
    warnings = []
    decision = None
    if boundary is not None:
        if paragraph_edges(left or "", right) != (boundary["left_edge"], boundary["right_edge"]):
            warnings.append(f"Pages {left_number}-{right_number}: paragraph decision needs review; boundary changed.")
        else:
            decision = boundary["decision"]
    if decision == "separate":
        if join is not None and join["status"] != "rejected":
            if not join_is_current(db, join):
                warnings.append(f"Pages {left_number}-{right_number}: boundary changed; join not applied.")
            elif join["status"] == "pending":
                warnings.append(f"Pages {left_number}-{right_number}: word join needs review.")
            else:
                warnings.append(f"Pages {left_number}-{right_number}: paragraph break overrides accepted word join.")
        return "separate", warnings
    if join is not None and join["right_page"] == right_number:
        if join["status"] == "rejected":
            if decision != "continue":
                return "separate", warnings
        else:
            if not join_is_current(db, join):
                warnings.append(f"Pages {left_number}-{right_number}: boundary changed; join not applied.")
            elif chapter_boundary:
                warnings.append(f"Pages {left_number}-{right_number}: chapter boundary; word join not applied.")
            elif join["status"] == "pending":
                warnings.append(f"Pages {left_number}-{right_number}: word join needs review.")
            elif join["status"] == "accepted":
                return "word", warnings
    elif left is not None and POSSIBLE_BREAK.search(left):
        warnings.append(f"Pages {left_number}-{right_number}: possible word break not automatically checked.")
    word_blocked = join is not None and join["status"] != "rejected"
    manual_blocked = (decision == "continue" and (chapter_boundary or word_blocked
                      or left is None or not ordinary_paragraph_edges(left, right)))
    if manual_blocked:
        warnings.append(f"Pages {left_number}-{right_number}: paragraph continuation blocked by chapter, "
                        "word join, or formatting; review the boundary.")
    automatic = (join is None and left is not None and continues_paragraph(left, right)
                 and layout_allows_paragraph(db, left_number, left, True)
                 and layout_allows_paragraph(db, right_number, right, False)
                 and not detected_first_line_indent(db, right_number, right))
    if not chapter_boundary and not word_blocked and (decision == "continue" and not manual_blocked
                                                      or decision is None and automatic):
        return "continue", warnings
    return "separate", warnings


def automatic_paragraph_boundary(db: sqlite3.Connection, left_number: int) -> tuple[
    Literal["word", "continue", "separate"], list[str]
]:
    left, right = page_text(db, left_number), page_text(db, left_number + 1)
    if left is None or right is None:
        raise ValueError("Both adjacent pages must be processed.")
    positions: dict[int, list[tuple[int, str, str]]] = {}
    uncertain_pages: set[int] = set()
    for chapter in db.execute(
        "SELECT * FROM chapters WHERE status != 'rejected' AND page_number IN (?, ?)",
        (left_number, left_number + 1),
    ):
        position = chapter_position(db, chapter)
        if position is None:
            uncertain_pages.add(chapter["page_number"])
        else:
            positions.setdefault(chapter["page_number"], []).append(
                (position, chapter["status"], chapter["title"])
            )
    chapter_boundary = chapter_boundary_at(left_number, left, right, positions, uncertain_pages)
    join = db.execute("SELECT * FROM page_joins WHERE left_page = ?", (left_number,)).fetchone()
    return resolve_paragraph_boundary(db, left_number, left, right, chapter_boundary, join, None)


def assemble_book(db: sqlite3.Connection) -> tuple[str, list[str]]:
    pages = db.execute("SELECT number, status FROM pages ORDER BY number").fetchall()
    if not pages or any(page["status"] != "complete" for page in pages):
        raise ValueError("Complete all selected pages before previewing the book.")
    if any(right["number"] != left["number"] + 1 for left, right in zip(pages, pages[1:])):
        raise ValueError("The selected page sequence has a missing page.")
    texts = [(page["number"], page_text(db, page["number"])) for page in pages]
    joins = {row["left_page"]: row for row in db.execute("SELECT * FROM page_joins")}
    boundaries = {row["left_page"]: row for row in db.execute("SELECT * FROM paragraph_boundaries")}
    chapters = db.execute(
        "SELECT * FROM chapters WHERE status != 'rejected' ORDER BY page_number, raw_offset, id"
    ).fetchall()
    positions: dict[int, list[tuple[int, str, str]]] = {}
    uncertain_pages: set[int] = set()
    warnings = []
    prior_suggestions = db.execute(
        "SELECT s.page_number, s.start, s.end, p.raw_text FROM suggestions s "
        "JOIN pages p ON p.number = s.page_number "
        "WHERE s.status = 'accepted' AND s.replacement != '' "
        "AND NOT EXISTS (SELECT 1 FROM page_edit_changes e WHERE e.suggestion_id = s.id) "
        "ORDER BY s.page_number"
    )
    affected = {item["page_number"] for item in prior_suggestions
                if splits_apostrophe_word(item["raw_text"], item["start"], item["end"])}
    for number in sorted(affected):
        warnings.append(f"Page {number}: accepted spelling suggestion splits an apostrophe word; review it.")
    for chapter in chapters:
        position = chapter_position(db, chapter)
        if position is None:
            uncertain_pages.add(chapter["page_number"])
            warnings.append(f"Page {chapter['page_number']}: chapter position needs to be placed or restored.")
        else:
            positions.setdefault(chapter["page_number"], []).append((position, chapter["status"], chapter["title"]))

    def marked(number: int, text: str) -> str:
        patches = sorted(
            (chapter_heading(text, position, title)
             for position, status, title in positions.get(number, []) if status == "accepted"),
            reverse=True,
        )
        if heading_overlaps([(index, start, end) for index, (start, end, _) in enumerate(patches)]):
            raise ValueError(f"Page {number}: chapter headings overlap; reposition or remove a chapter.")
        for start, end, replacement in patches:
            text = text[:start] + replacement + text[end:]
        return text

    result = texts[0][1]
    if result is None:
        raise ValueError("The first page has no completed text.")
    result = marked(texts[0][0], result)
    for (left_number, left_text), (right_number, right_text) in zip(texts, texts[1:]):
        if right_text is None:
            raise ValueError(f"Page {right_number} has no completed text.")
        right_marked = marked(right_number, right_text)
        chapter_boundary = chapter_boundary_at(left_number, left_text, right_text, positions, uncertain_pages)
        outcome, boundary_warnings = resolve_paragraph_boundary(
            db, left_number, left_text, right_text, chapter_boundary,
            joins.get(left_number), boundaries.get(left_number),
        )
        warnings.extend(boundary_warnings)
        if outcome == "word":
            result = result.rstrip()[:-1] + right_marked.lstrip()
        elif outcome == "continue":
            result = result.rstrip() + " " + right_marked.lstrip()
        else:
            result += "\n\n" + right_marked
    last_number, last_text = texts[-1]
    if last_text is not None and POSSIBLE_BREAK.search(last_text):
        warnings.append(f"Page {last_number}: possible word break at end of selected pages.")
    return result, warnings


def preview_book(project: Path) -> tuple[str, list[str]]:
    with connect(project) as db:
        require_legacy_editing(db)
        ensure_join_table(db)
        ensure_chapter_tables(db)
        ensure_page_edit_tables(db)
        db.execute("BEGIN")
        return assemble_book(db)


@contextmanager
def atomic_output(destination: Path) -> Iterator[Path]:
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".export-", suffix=destination.suffix,
                                     delete=False) as output:
        temporary = Path(output.name)
    try:
        yield temporary
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def save_book_markdown(project: Path) -> tuple[str, list[str]] | None:
    destination = project / "book.md"
    with connect(project) as db:
        ensure_join_table(db)
        ensure_chapter_tables(db)
        ensure_page_edit_tables(db)
        # Serialize cache updates with review/OCR writers across application processes.
        db.execute("BEGIN IMMEDIATE")
        require_legacy_editing(db)
        if not db.execute("SELECT 1 FROM pages").fetchone() or db.execute(
            "SELECT 1 FROM pages WHERE status != 'complete' LIMIT 1"
        ).fetchone():
            destination.unlink(missing_ok=True)
            return None
        text, warnings = assemble_book(db)
        markdown = text + ("" if text.endswith("\n") or not text else "\n")
        if not destination.exists() or destination.read_text(encoding="utf-8") != markdown:
            with atomic_output(destination) as temporary:
                temporary.write_text(markdown, encoding="utf-8", newline="\n")
        return markdown, warnings
