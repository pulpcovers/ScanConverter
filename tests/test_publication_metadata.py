import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import core
import publication_metadata
from publication_metadata import (
    PublicationMetadata, generated_epub_identifier, load_metadata, read_cover, save_metadata,
)


class PublicationMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-metadata-")
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)

    def save(self, revision, metadata):
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            return save_metadata(db, revision, metadata)

    def test_round_trip_reopen_and_remove_cover_without_source_file(self):
        source = self.project / "cover.png"
        Image.new("RGB", (40, 60), "red").save(source)
        cover = read_cover(source)
        metadata = PublicationMetadata(
            title="A café in space", authors=("First Author", "Second Author"), language="en-US",
            publisher="Example Press", publication_date="1950-01-02", description="A description.\nMore text.",
            rights="Public domain", identifier="978-1-2345", subjects=("Science fiction", "Adventure"),
            cover=cover,
        )
        self.assertEqual(self.save(0, metadata), 1)
        source.unlink()
        with core.connect(self.project) as db:
            self.assertEqual(load_metadata(db), (metadata, 1))
        self.assertEqual(self.save(1, metadata), 1)
        without_cover = replace(metadata, cover=None)
        self.assertEqual(self.save(1, without_cover), 2)
        with core.connect(self.project) as db:
            self.assertEqual(load_metadata(db), (without_cover, 2))
            self.assertIsNone(db.execute("SELECT cover FROM publication_metadata").fetchone()[0])

    def test_old_project_remains_unchanged_until_metadata_is_saved(self):
        with core.connect(self.project) as db:
            db.execute("CREATE TABLE pages (number INTEGER)")
            db.execute("INSERT INTO pages VALUES (7)")
            self.assertEqual(load_metadata(db), (PublicationMetadata(), 0))
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='publication_metadata'").fetchone())
        self.assertEqual(self.save(0, PublicationMetadata()), 0)
        self.assertEqual(self.save(0, PublicationMetadata(title="A book")), 1)
        with core.connect(self.project) as db:
            self.assertEqual(db.execute("SELECT number FROM pages").fetchone()[0], 7)
            self.assertEqual(load_metadata(db)[0].title, "A book")

    def test_sixteen_bit_grayscale_cover_preview_is_scaled_not_clipped(self):
        source = self.project / "cover16.png"
        gradient = Image.new("I;16", (256, 4))
        gradient.putdata([x * 257 for x in range(256)] * 4)
        gradient.save(source)
        cover = read_cover(source)
        with Image.open(io.BytesIO(cover.thumbnail)) as preview:
            values = [pixel[0] for pixel in preview.convert("RGBA").getdata()]
        self.assertLess(min(values), 10)
        self.assertLess(sum(value == 255 for value in values) / len(values), 0.05)

    def test_conflicting_save_does_not_replace_other_window_changes(self):
        first = PublicationMetadata(title="First")
        second = PublicationMetadata(title="Second")
        self.assertEqual(self.save(0, first), 1)
        with self.assertRaisesRegex(ValueError, "changed in another window"):
            self.save(0, second)
        with core.connect(self.project) as db:
            self.assertEqual(load_metadata(db), (first, 1))

    def test_invalid_images_and_oversized_covers_are_rejected(self):
        invalid = self.project / "invalid.png"
        invalid.write_bytes(b"not an image")
        with self.assertRaisesRegex(ValueError, "Cannot read"):
            read_cover(invalid)
        gif = self.project / "cover.gif"
        Image.new("RGB", (10, 10)).save(gif)
        with self.assertRaisesRegex(ValueError, "PNG or JPEG"):
            read_cover(gif)
        animated = self.project / "animated.png"
        first = Image.new("RGB", (10, 10), "red")
        first.save(animated, save_all=True, append_images=[Image.new("RGB", (10, 10), "blue")])
        with self.assertRaisesRegex(ValueError, "single-frame"):
            read_cover(animated)
        jpeg = self.project / "cover.jpg"
        Image.new("CMYK", (12, 14)).save(jpeg)
        self.assertEqual(read_cover(jpeg).media_type, "image/jpeg")
        with patch.object(publication_metadata, "MAX_PAGE_BYTES", 16):
            with self.assertRaisesRegex(ValueError, "at most"):
                read_cover(jpeg)
        data = io.BytesIO()
        Image.new("RGB", (100, 100)).save(data, format="PNG")
        invalid.write_bytes(data.getvalue()[:40])
        with self.assertRaisesRegex(ValueError, "Cannot read"):
            read_cover(invalid)

    def test_corrupt_saved_metadata_is_reported(self):
        self.assertEqual(self.save(0, PublicationMetadata(title="A book")), 1)
        with core.connect(self.project) as db:
            db.execute("UPDATE publication_metadata SET content = ?", ("not-json",))
        with core.connect(self.project) as db:
            with self.assertRaisesRegex(ValueError, "Invalid publication metadata"):
                load_metadata(db)

    def test_save_requires_transaction(self):
        with core.connect(self.project) as db:
            with self.assertRaisesRegex(ValueError, "write transaction"):
                save_metadata(db, 0, PublicationMetadata(title="A book"))

    def test_generated_epub_identifier_is_stable_and_invalid_saved_value_is_reported(self):
        with core.connect(self.project) as db:
            db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            with self.assertRaisesRegex(ValueError, "write transaction"):
                generated_epub_identifier(db)
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            identifier = generated_epub_identifier(db)
        self.assertRegex(identifier, r"^urn:uuid:[0-9a-f-]{36}$")
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(generated_epub_identifier(db), identifier)
            db.execute("UPDATE metadata SET value='bad' WHERE key='epub_generated_identifier'")
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "saved EPUB identifier is invalid"):
                generated_epub_identifier(db)


if __name__ == "__main__":
    unittest.main()
