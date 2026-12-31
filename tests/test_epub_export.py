import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from PIL import Image
import pypandoc

import core
import epub_export
from book_document import Block, BookText, TextRun
from publication_metadata import PublicationMetadata, read_cover

OPF = "{http://www.idpf.org/2007/opf}"
DC = "{http://purl.org/dc/elements/1.1/}"
XHTML = "{http://www.w3.org/1999/xhtml}"
EPUB = "{http://www.idpf.org/2007/ops}"


def sample_book():
    specifications = (
        ("paragraph", False, (("Preface.", False, False),)),
        ("part", True, (("Part café", False, False),)),
        ("chapter", False, (("Chapter 😀", True, False),)),
        ("paragraph", False, (("A <tag> & ", False, False), ("bold", True, False),
                              (" and ", False, False), ("both", True, True),
                              ("\tend\nnext", False, False))),
        ("quote", True, (("A quiet quote.", False, True),)),
        ("scene_break", False, ()),
        ("section", False, (("Section", False, False),)),
        ("paragraph", False, ()),
        ("chapter", False, (("Next chapter", False, False),)),
        ("paragraph", False, (("The end.", False, False),)),
    )
    runs, blocks = [], []
    offset = 0
    for index, (kind, centered, pieces) in enumerate(specifications):
        if index:
            runs.append(TextRun("\n\n"))
            offset += 2
        start = offset
        for text, bold, italic in pieces:
            runs.append(TextRun(text, bold, italic))
            offset += len(text)
        blocks.append(Block(str(index), kind, start, offset, centered=centered))
    return BookText(tuple(runs), (), tuple(blocks))


class EpubExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-epub-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        cover = self.root / "cover.png"
        Image.new("RGB", (40, 60), "red").save(cover)
        self.metadata = PublicationMetadata(
            title="A café & a book", authors=("First Author", "Second Author"), language="en-US",
            publisher="Example Press", publication_date="1950-01-02", description="A <description>.",
            rights="Public domain", identifier="isbn:978-1-2345", subjects=("Fiction", "Adventure"),
            cover=read_cover(cover),
        )
        self.book = sample_book()
        self.output = self.root / "book.epub"

    def test_epub_has_metadata_cover_reading_order_formatting_and_navigation(self):
        epub_export.export_epub(self.book, self.metadata, self.metadata.identifier, self.output)
        with zipfile.ZipFile(self.output) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.infolist()[0].filename, "mimetype")
            self.assertEqual(archive.infolist()[0].compress_type, zipfile.ZIP_STORED)
            self.assertEqual(archive.read("mimetype"), b"application/epub+zip")
            package = ET.fromstring(archive.read("EPUB/package.opf"))
            meta = package.find(f"{OPF}metadata")
            self.assertEqual(meta.find(f"{DC}identifier").text, self.metadata.identifier)
            self.assertEqual(meta.find(f"{DC}title").text, self.metadata.title)
            self.assertEqual(meta.find(f"{DC}language").text, self.metadata.language)
            self.assertEqual([x.text for x in meta.findall(f"{DC}creator")], list(self.metadata.authors))
            self.assertEqual(meta.find(f"{DC}publisher").text, self.metadata.publisher)
            self.assertEqual(meta.find(f"{DC}date").text, self.metadata.publication_date)
            self.assertEqual(meta.find(f"{DC}description").text, self.metadata.description)
            self.assertEqual(meta.find(f"{DC}rights").text, self.metadata.rights)
            self.assertEqual([x.text for x in meta.findall(f"{DC}subject")], list(self.metadata.subjects))
            items = {x.get("id"): x for x in package.find(f"{OPF}manifest")}
            self.assertEqual(items["cover-image"].get("properties"), "cover-image")
            self.assertEqual(archive.read("EPUB/" + items["cover-image"].get("href")),
                             self.metadata.cover.data)
            spine = [x.get("idref") for x in package.find(f"{OPF}spine")]
            self.assertEqual(spine[0], "cover-page")
            contents = []
            for item_id in spine[1:]:
                document = ET.fromstring(archive.read("EPUB/" + items[item_id].get("href")))
                body = document.find(f"{XHTML}body")
                contents.extend(list(body))
            actual = ["".join(item.itertext()) for item in contents]
            expected = [self.book.text[block.start:block.end] for block in self.book.blocks]
            self.assertEqual(actual, expected)
            self.assertEqual(contents[1].get("class"), "centered")
            self.assertEqual(contents[4].find(f"{XHTML}p").get("class"), "centered")
            self.assertIsNotNone(contents[3].find(f".//{XHTML}strong/{XHTML}em"))
            self.assertEqual(contents[5].tag, f"{XHTML}hr")
            nav = ET.fromstring(archive.read("EPUB/nav.xhtml"))
            toc = next(node for node in nav.iter(f"{XHTML}nav") if node.get(f"{EPUB}type") == "toc")
            links = toc.findall(f".//{XHTML}a")
            self.assertEqual([item.text for item in links],
                             ["Beginning", "Part café", "Chapter 😀", "Section", "Next chapter"])
            for link in links:
                target = urlsplit(link.get("href"))
                document = ET.fromstring(archive.read("EPUB/" + unquote(target.path)))
                if target.fragment:
                    self.assertTrue(any(node.get("id") == target.fragment for node in document.iter()))
            part = toc.find(f"{XHTML}ol/{XHTML}li[2]")
            chapter = part.find(f"{XHTML}ol/{XHTML}li")
            self.assertEqual(chapter.find(f"{XHTML}a").text, "Chapter 😀")
            self.assertEqual(chapter.find(f"{XHTML}ol/{XHTML}li/{XHTML}a").text, "Section")

    def test_heading_free_book_has_navigation_without_cover(self):
        text = "A book with no headings."
        book = BookText((TextRun(text),), (), (Block("p", "paragraph", 0, len(text)),))
        metadata = PublicationMetadata(title="Untitled structure", language="en")
        epub_export.export_epub(book, metadata, "urn:uuid:12345678-1234-1234-1234-123456789abc", self.output)
        with zipfile.ZipFile(self.output) as archive:
            nav = ET.fromstring(archive.read("EPUB/nav.xhtml"))
            self.assertEqual(nav.find(f".//{XHTML}nav/{XHTML}ol/{XHTML}li/{XHTML}a").text, metadata.title)
            package = ET.fromstring(archive.read("EPUB/package.opf"))
            self.assertFalse(any(item.get("properties") == "cover-image" for item in package.find(f"{OPF}manifest")))
            self.assertNotIn("EPUB/cover.xhtml", archive.namelist())

    def test_duplicate_headings_have_distinct_navigation_targets(self):
        source = "Same\n\nFirst.\n\nSame\n\nSecond."
        book = BookText((TextRun(source),), (), (
            Block("a", "chapter", 0, 4), Block("b", "paragraph", 6, 12),
            Block("c", "chapter", 14, 18), Block("d", "paragraph", 20, 27),
        ))
        epub_export.export_epub(book, PublicationMetadata(title="Book", language="en"), "id", self.output)
        with zipfile.ZipFile(self.output) as archive:
            nav = ET.fromstring(archive.read("EPUB/nav.xhtml"))
            links = nav.findall(f".//{XHTML}nav/{XHTML}ol/{XHTML}li/{XHTML}a")
            self.assertEqual([link.text for link in links], ["Same", "Same"])
            self.assertNotEqual(links[0].get("href"), links[1].get("href"))

    def test_invalid_metadata_protected_text_and_write_failure_preserve_destination(self):
        self.output.write_bytes(b"previous")
        for metadata, message in (
                (replace(self.metadata, title=""), "title"),
                (replace(self.metadata, language="en_US"), "language"),
                (replace(self.metadata, language="zz"), "language"),
                (replace(self.metadata, publication_date="2023-02-29"), "calendar date"),
                (replace(self.metadata, publication_date="not-a-date"), "Publication date"),
                (replace(self.metadata, authors=("",)), "Author"),
                (replace(self.metadata, subjects=(" ",)), "Subject"),
                (replace(self.metadata, description="A\rB"), "carriage return"),
                (replace(self.metadata, rights="Bad\x00value"), "Rights")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    epub_export.export_epub(self.book, metadata, "example", self.output)
        protected = BookText(self.book.runs, self.book.markers,
                             (Block("protected", "paragraph", 0, len(self.book.text), protected=True),))
        with self.assertRaisesRegex(ValueError, "protected OCR markup"):
            epub_export.export_epub(protected, self.metadata, "example", self.output)
        blank_heading = BookText((), (), (Block("blank", "chapter", 0, 0),))
        with self.assertRaisesRegex(ValueError, "empty chapter heading"):
            epub_export.export_epub(blank_heading, self.metadata, "example", self.output)
        with patch.object(epub_export, "_package", side_effect=OSError("disk problem")):
            with self.assertRaisesRegex(OSError, "disk problem"):
                epub_export.export_epub(self.book, self.metadata, "example", self.output)
        self.assertEqual(self.output.read_bytes(), b"previous")

    def test_pandoc_can_read_the_generated_epub(self):
        epub_export.export_epub(self.book, self.metadata, self.metadata.identifier, self.output)
        result = subprocess.run(
            [pypandoc.get_pandoc_path(), "--from=epub", "--to=plain", "--wrap=none", str(self.output)],
            text=True, encoding="utf-8", capture_output=True, timeout=30, check=True,
        )
        for fragment in ("Preface.", "Part café", "Chapter 😀", "A <tag> &", "A quiet quote.", "The end."):
            self.assertIn(fragment, result.stdout)
        self.assertLess(result.stdout.index("Preface."), result.stdout.index("Chapter 😀"))
        self.assertLess(result.stdout.index("Chapter 😀"), result.stdout.index("The end."))


if __name__ == "__main__":
    unittest.main()
