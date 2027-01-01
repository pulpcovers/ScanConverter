"""Project-level bibliographic metadata and an optional owned cover image."""

import io
import json
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from core import MAX_PAGE_BYTES, MAX_PIXELS, eight_bit


@dataclass(frozen=True)
class CoverImage:
    name: str
    data: bytes
    media_type: str
    width: int
    height: int
    thumbnail: bytes


@dataclass(frozen=True)
class PublicationMetadata:
    title: str = ""
    authors: tuple[str, ...] = ()
    language: str = ""
    publisher: str = ""
    publication_date: str = ""
    description: str = ""
    rights: str = ""
    identifier: str = ""
    subjects: tuple[str, ...] = ()
    cover: CoverImage | None = None


def _cover_from_bytes(data: bytes, name: str) -> CoverImage:
    if not name or "\x00" in name or Path(name).name != name:
        raise ValueError("The cover image must have a valid filename.")
    if not data or len(data) > MAX_PAGE_BYTES:
        raise ValueError("The cover must be a nonempty image of at most 100 MiB.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            media_type = {"PNG": "image/png", "JPEG": "image/jpeg"}.get(image.format)
            if media_type is None:
                raise ValueError("The cover must be a PNG or JPEG image.")
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("The cover exceeds 100 million pixels.")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("The cover must be a single-frame image.")
            image.load()
            width, height = image.size
            image.thumbnail((220, 220))
            preview = eight_bit(ImageOps.exif_transpose(image))
            preview.thumbnail((160, 200))
            output = io.BytesIO()
            preview.convert("RGBA").save(output, format="PNG")
            return CoverImage(name, data, media_type, width, height, output.getvalue())
    except (UnidentifiedImageError, OSError, EOFError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Cannot read the cover image: {exc}") from exc


def read_cover(path: Path) -> CoverImage:
    with path.open("rb") as source:
        data = source.read(MAX_PAGE_BYTES + 1)
    return _cover_from_bytes(data, path.name)


def validate_cover(cover: CoverImage) -> None:
    if _cover_from_bytes(cover.data, cover.name) != cover:
        raise ValueError("The cover image no longer matches its saved details.")


def generated_epub_identifier(db: sqlite3.Connection) -> str:
    if not db.in_transaction:
        raise ValueError("A write transaction is required.")
    row = db.execute("SELECT value FROM metadata WHERE key = 'epub_generated_identifier'").fetchone()
    if row is None:
        identifier = f"urn:uuid:{uuid.uuid4()}"
        db.execute("INSERT INTO metadata (key, value) VALUES ('epub_generated_identifier', ?)", (identifier,))
        return identifier
    identifier = row[0]
    try:
        if not isinstance(identifier, str) or not identifier.startswith("urn:uuid:"):
            raise ValueError
        value = identifier[len("urn:uuid:"):]
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError) as exc:
        raise ValueError("The saved EPUB identifier is invalid.") from exc
    return identifier


def _row(db: sqlite3.Connection):
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'publication_metadata'"
    ).fetchone()
    if not exists:
        return None
    return db.execute("SELECT revision, content, cover FROM publication_metadata WHERE id = 1").fetchone()


def load_metadata(db: sqlite3.Connection) -> tuple[PublicationMetadata, int]:
    row = _row(db)
    if row is None:
        return PublicationMetadata(), 0
    try:
        content = json.loads(row[1])
        if not isinstance(content, dict) or type(content.get("version")) is not int or content["version"] != 1:
            raise ValueError("Unsupported publication metadata version.")
        def text_field(key: str) -> str:
            value = content.get(key)
            if not isinstance(value, str):
                raise ValueError(f"Invalid publication metadata field: {key}.")
            return value

        def list_field(key: str) -> tuple[str, ...]:
            value = content.get(key)
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
                raise ValueError(f"Invalid publication metadata field: {key}.")
            return tuple(value)

        if type(row[0]) is not int or row[0] < 1:
            raise ValueError("Invalid publication metadata revision.")
        if "cover_name" not in content:
            raise ValueError("Invalid saved cover image.")
        name, data = content["cover_name"], row[2]
        if name is None and data is None:
            cover = None
        elif isinstance(name, str) and isinstance(data, bytes):
            cover = _cover_from_bytes(data, name)
        else:
            raise ValueError("Invalid saved cover image.")
        return PublicationMetadata(
            title=text_field("title"), authors=list_field("authors"), language=text_field("language"),
            publisher=text_field("publisher"), publication_date=text_field("publication_date"),
            description=text_field("description"), rights=text_field("rights"), identifier=text_field("identifier"),
            subjects=list_field("subjects"), cover=cover,
        ), row[0]
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Invalid publication metadata: {exc}") from exc


def save_metadata(db: sqlite3.Connection, expected_revision: int, metadata: PublicationMetadata) -> int:
    if not db.in_transaction:
        raise ValueError("A write transaction is required.")
    if any(not isinstance(value, str) for value in (
            metadata.title, metadata.language, metadata.publisher, metadata.publication_date,
            metadata.description, metadata.rights, metadata.identifier)):
        raise ValueError("Publication metadata fields must be text.")
    if any(not isinstance(values, tuple) or not all(isinstance(item, str) and item.strip() for item in values)
           for values in (metadata.authors, metadata.subjects)):
        raise ValueError("Authors and subjects must be lists of nonempty text entries.")
    if metadata.cover is not None:
        validate_cover(metadata.cover)
    row = _row(db)
    revision = row[0] if row is not None else 0
    if revision != expected_revision:
        raise ValueError("Book metadata changed in another window. Copy your changes, then cancel and reopen it.")
    content = json.dumps({
        "version": 1,
        "title": metadata.title,
        "authors": metadata.authors,
        "language": metadata.language,
        "publisher": metadata.publisher,
        "publication_date": metadata.publication_date,
        "description": metadata.description,
        "rights": metadata.rights,
        "identifier": metadata.identifier,
        "subjects": metadata.subjects,
        "cover_name": metadata.cover.name if metadata.cover else None,
    }, ensure_ascii=False)
    cover = metadata.cover.data if metadata.cover else None
    if row is None and metadata == PublicationMetadata():
        return revision
    if row is not None and row[1] == content and row[2] == cover:
        return revision
    db.execute("""
        CREATE TABLE IF NOT EXISTS publication_metadata (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            revision INTEGER NOT NULL,
            content TEXT NOT NULL,
            cover BLOB
        )
    """)
    if row is None:
        db.execute("INSERT INTO publication_metadata VALUES (1, ?, ?, ?)", (1, content, cover))
    else:
        updated = db.execute(
            "UPDATE publication_metadata SET revision = ?, content = ?, cover = ? "
            "WHERE id = 1 AND revision = ?", (revision + 1, content, cover, revision)
        )
        if updated.rowcount != 1:
            raise ValueError("Book metadata changed in another window. Copy your changes, then cancel and reopen it.")
    return revision + 1
