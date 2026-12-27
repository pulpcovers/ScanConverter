import io
import http.server
import json
import tempfile
import threading
import types
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from markdown_it import MarkdownIt

import book_exports
import core


class Checker:
    def unknown(self, words):
        return set(words) & {"quik", "pente", "conters", "penteconters"}

    def correction(self, word):
        return "quick" if word == "quik" else None


class BookExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-export-")
        self.root = Path(self.temporary.name)
        self.workspaces = patch.object(core, "WORKSPACES", self.root / "workspaces")
        self.workspaces.start()
        source = self.root / "book.cbz"
        image = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(image, format="PNG")
        with zipfile.ZipFile(source, "w") as archive:
            for name in ("page1.png", "page2.png"):
                archive.writestr(name, image.getvalue())
        self.project = core.create_project(source, core.inspect_source(source), 1, 2)

    def tearDown(self):
        self.workspaces.stop()
        self.temporary.cleanup()

    def process(self, number, text):
        core.process_page(self.project, number, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult(text, text)))

    def test_completed_markdown_updates_for_decisions_edits_chapters_and_joins(self):
        self.process(1, "the quik fox met pente-")
        saved = self.project / "book.md"
        self.assertFalse(saved.exists())
        self.process(2, "conters at sea.")
        self.assertEqual(saved.read_text(encoding="utf-8"), "the quik fox met pente-\n\nconters at sea.\n")
        with core.connect(self.project) as db:
            suggestion = db.execute("SELECT id FROM suggestions WHERE original = 'quik'").fetchone()[0]
        core.set_decision(self.project, suggestion, "accepted")
        core.set_join_decision(self.project, 1, "accepted")
        core.set_join_decision(self.project, 1, "accepted")
        self.assertEqual(saved.read_text(encoding="utf-8"), "the quick fox met penteconters at sea.\n")
        core.set_custom_correction(self.project, suggestion, "quicker")
        self.assertTrue(saved.read_text(encoding="utf-8").startswith("the quicker fox"))
        with core.connect(self.project) as db:
            current = core.page_text(db, 2)
        core.save_page_edit(self.project, 2, current, "conters in port.")
        self.assertIn("penteconters in port.", saved.read_text(encoding="utf-8"))
        core.undo_page_edit(self.project, 2)
        self.assertIn("penteconters at sea.", saved.read_text(encoding="utf-8"))
        chapter = core.add_chapter(self.project, 1, 0, "Opening")
        self.assertTrue(saved.read_text(encoding="utf-8").startswith("# Opening\n\n"))
        core.rename_chapter(self.project, chapter, "At sea")
        self.assertTrue(saved.read_text(encoding="utf-8").startswith("# At sea\n\n"))
        core.set_chapter_decision(self.project, chapter, "rejected")
        self.assertNotIn("# At sea", saved.read_text(encoding="utf-8"))
        core.set_chapter_decision(self.project, chapter, "accepted")
        core.remove_chapter(self.project, chapter)
        self.assertNotIn("# At sea", saved.read_text(encoding="utf-8"))
        old_time = saved.stat().st_mtime_ns
        core.save_book_markdown(self.project)
        self.assertEqual(saved.stat().st_mtime_ns, old_time)

    def test_titles_promote_existing_markdown_without_duplicates_or_source_edits(self):
        for line in ("Chapter One", "### Chapter One ###", "## *Chapter One*",
                     "Chapter One\n====", "Chapter One\n----"):
            with self.subTest(line=line):
                start, end, heading = core.chapter_heading("Before\n\n" + line + "\n\nBody", 8, "Chapter One")
                assembled = ("Before\n\n" + line + "\n\nBody")
                assembled = assembled[:start] + heading + assembled[end:]
                self.assertEqual(assembled.count("Chapter One"), 1)
                self.assertTrue(assembled.startswith("Before\n\n# "))
                self.assertTrue(assembled.endswith("\n\nBody"))
                self.assertNotIn("====", assembled)
                if "\n" in line:
                    self.assertEqual(assembled, "Before\n\n# Chapter One\n\nBody")
        self.process(1, "## Chapter One\n\nBody with *italics*.")
        self.process(2, "The end.")
        core.add_chapter(self.project, 1, 0, "Chapter One")
        self.assertEqual(core.preview_book(self.project)[0],
                         "# Chapter One\n\nBody with *italics*.\n\nThe end.")
        with core.connect(self.project) as db:
            self.assertTrue(core.page_text(db, 1).startswith("## Chapter One"))
        core.add_chapter(self.project, 2, 0, "A *literal* title")
        self.assertIn("# A \\*literal\\* title\n\nThe end.", core.preview_book(self.project)[0])

    def test_promoting_chapter_titles_preserves_independent_scene_separators(self):
        for title in ("# Chapter One", "### **Chapter One**", "    Chapter One"):
            with self.subTest(title=title):
                source = title + "\n---\nBody."
                start, end, replacement = core.chapter_heading(source, 0, "Chapter One")
                assembled = source[:start] + replacement + source[end:]
                self.assertEqual(sum(token.type == "hr" for token in MarkdownIt().parse(assembled)), 1)
                self.assertIn("\n---\nBody.", assembled)
        self.process(1, "# Chapter One\n---\nBody.")
        self.process(2, "The end.")
        core.add_chapter(self.project, 1, 0, "Chapter One")
        destination = self.root / "export.md"
        book_exports.export_book(self.project, destination, "md")
        self.assertIn("\n---\nBody.", destination.read_text(encoding="utf-8"))
        self.assertEqual(destination.read_bytes(), (self.project / "book.md").read_bytes())

    def test_overlapping_chapters_are_rejected_before_and_after_ocr_completion(self):
        self.process(1, "Chapter One\n\nBody.")
        chapter = core.add_chapter(self.project, 1, 0, "Chapter One")
        for completed in (False, True):
            with self.subTest(completed=completed):
                if completed:
                    self.process(2, "The end.")
                saved = self.project / "book.md"
                previous = saved.read_bytes() if saved.exists() else None
                with self.assertRaisesRegex(ValueError, "chapter headings overlap") as error:
                    core.add_chapter(self.project, 1, 8, "Midpoint")
                self.assertNotIn("Changes were saved", str(error.exception))
                with core.connect(self.project) as db:
                    rows = db.execute("SELECT id, title FROM chapters").fetchall()
                    self.assertEqual([tuple(row) for row in rows], [(chapter, "Chapter One")])
                self.assertEqual(saved.read_bytes() if saved.exists() else None, previous)

    def test_renaming_accepting_and_repositioning_chapters_cannot_create_overlaps(self):
        text = "Chapter One\n\nBody."
        self.process(1, text)
        self.process(2, "The end.")
        first = core.add_chapter(self.project, 1, 0, "Opening")
        second = core.add_chapter(self.project, 1, 8, "Midpoint")
        with self.assertRaisesRegex(ValueError, "chapter headings overlap"):
            core.rename_chapter(self.project, first, "Chapter One")
        with core.connect(self.project) as db:
            self.assertEqual(db.execute("SELECT title FROM chapters WHERE id = ?", (first,)).fetchone()[0],
                             "Opening")
        core.set_chapter_decision(self.project, first, "rejected")
        core.rename_chapter(self.project, first, "Chapter One")
        with self.assertRaisesRegex(ValueError, "chapter headings overlap"):
            core.set_chapter_decision(self.project, first, "accepted")
        with core.connect(self.project) as db:
            self.assertEqual(db.execute("SELECT status FROM chapters WHERE id = ?", (first,)).fetchone()[0],
                             "rejected")
        core.set_chapter_decision(self.project, second, "rejected")
        core.set_chapter_decision(self.project, first, "accepted")
        core.add_chapter(self.project, 1, text.index("Body."), "Body.", second)
        core.set_chapter_decision(self.project, second, "accepted")
        with self.assertRaisesRegex(ValueError, "chapter headings overlap"):
            core.add_chapter(self.project, 1, 8, "Midpoint", second)
        with core.connect(self.project) as db:
            row = db.execute("SELECT raw_offset, title FROM chapters WHERE id = ?", (second,)).fetchone()
            self.assertEqual(tuple(row), (text.index("Body."), "Body."))

    def test_multiple_legacy_chapter_conflicts_can_be_repaired_incrementally(self):
        text = "Chapter One\n\nChapter Two\n\nBody."
        self.process(1, text)
        self.process(2, "The end.")
        core.add_chapter(self.project, 1, 0, "Chapter One")
        core.add_chapter(self.project, 1, text.index("Chapter Two"), "Chapter Two")
        with core.connect(self.project) as db:
            invalid = [db.execute(
                "INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status) "
                "VALUES (1, ?, 'Midpoint', 'manual', 'accepted', 'accepted')", (position,)
            ).lastrowid for position in (text.index("One"), text.index("Two"))]
        with self.assertRaisesRegex(ValueError, "Changes were saved.*chapter headings overlap"):
            core.remove_chapter(self.project, invalid[0])
        with core.connect(self.project) as db:
            self.assertIsNone(db.execute("SELECT id FROM chapters WHERE id = ?", (invalid[0],)).fetchone())
        core.remove_chapter(self.project, invalid[1])
        self.assertEqual(core.preview_book(self.project)[0], "# Chapter One\n\n# Chapter Two\n\nBody.\n\nThe end.")

    def test_real_md_docx_and_odt_contain_heading_styles_formatting_and_unicode(self):
        self.process(1, "## Chapter One\n\nA *quiet* caf\u00e9 with **bold** text.")
        self.process(2, "The end.")
        core.add_chapter(self.project, 1, 0, "Chapter One")
        for format in ("md", "docx", "odt"):
            with self.subTest(format=format):
                destination = self.root / f"export.{format}"
                book_exports.export_book(self.project, destination, format)
                if format == "md":
                    self.assertEqual(destination.read_bytes(), (self.project / "book.md").read_bytes())
                    continue
                with zipfile.ZipFile(destination) as document:
                    self.assertIsNone(document.testzip())
                    if format == "docx":
                        namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                        content = ET.fromstring(document.read("word/document.xml"))
                        headings = [
                            p for p in content.findall(".//w:p", namespace)
                            if (style := p.find("w:pPr/w:pStyle", namespace)) is not None
                            and style.get(f"{{{namespace['w']}}}val") == "Heading1"
                        ]
                        self.assertEqual(["".join(p.itertext()) for p in headings], ["Chapter One"])
                        self.assertTrue(content.findall(".//w:i", namespace))
                        self.assertTrue(content.findall(".//w:b", namespace))
                    else:
                        namespace = {"text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
                                     "fo": "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"}
                        self.assertEqual(document.read("mimetype"), b"application/vnd.oasis.opendocument.text")
                        content = ET.fromstring(document.read("content.xml"))
                        headings = content.findall(".//text:h", namespace)
                        self.assertEqual(["".join(h.itertext()) for h in headings], ["Chapter One"])
                        self.assertEqual(headings[0].get(f"{{{namespace['text']}}}outline-level"), "1")
                        styles = document.read("content.xml") + document.read("styles.xml")
                        self.assertIn(b'fo:font-style="italic"', styles)
                        self.assertIn(b'fo:font-weight="bold"', styles)
                    self.assertIn("caf\u00e9", "".join(content.itertext()))
                    self.assertEqual("".join(content.itertext()).count("Chapter One"), 1)

    def test_failed_conversion_preserves_existing_export_and_cache(self):
        self.process(1, "Body")
        self.process(2, "End")
        destination = self.root / "export.docx"
        destination.write_bytes(b"previous export")
        with patch.object(book_exports.pypandoc, "get_pandoc_path", side_effect=OSError("missing converter")):
            with self.assertRaisesRegex(ValueError, "missing converter"):
                book_exports.export_book(self.project, destination, "docx")
        self.assertEqual(destination.read_bytes(), b"previous export")
        self.assertEqual((self.project / "book.md").read_text(encoding="utf-8"), "Body\n\nEnd\n")
        self.assertFalse(list(self.root.glob(".export-*")))
        with patch.object(core.Path, "replace", side_effect=OSError("locked")):
            with self.assertRaisesRegex(ValueError, "Changes were saved.*locked"):
                core.add_chapter(self.project, 1, 0, "Opening")
        with core.connect(self.project) as db:
            self.assertEqual(db.execute("SELECT title FROM chapters").fetchone()[0], "Opening")
        core.save_book_markdown(self.project)
        self.assertTrue((self.project / "book.md").read_text(encoding="utf-8").startswith("# Opening"))

    def test_incomplete_books_cannot_export_or_leave_a_stale_markdown_copy(self):
        self.process(1, "Body")
        destination = self.root / "export.md"
        with self.assertRaisesRegex(ValueError, "Complete all selected pages"):
            book_exports.export_book(self.project, destination, "md")
        self.assertFalse(destination.exists())
        (self.project / "book.md").write_text("stale")
        self.assertIsNone(core.save_book_markdown(self.project))
        self.assertFalse((self.project / "book.md").exists())

    def test_clear_paragraph_continuations_are_not_split_in_saved_or_exported_books(self):
        left = "Before.\n\nTwo Nubians came for me in the first pink flush of dawn,"
        right = "walking on bare black feet.\n\nA new paragraph."
        self.process(1, left)
        self.process(2, right)
        expected = left + " " + right
        self.assertEqual(core.preview_book(self.project)[0], expected)
        self.assertEqual((self.project / "book.md").read_text(encoding="utf-8"), expected + "\n")
        for format in ("docx", "odt"):
            with self.subTest(format=format):
                destination = self.root / f"continued.{format}"
                book_exports.export_book(self.project, destination, format)
                with zipfile.ZipFile(destination) as document:
                    if format == "docx":
                        namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                        content = ET.fromstring(document.read("word/document.xml"))
                        paragraphs = content.findall(".//w:body/w:p", namespace)
                    else:
                        namespace = {"office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
                                     "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0"}
                        content = ET.fromstring(document.read("content.xml"))
                        paragraphs = content.findall(".//office:text/text:p", namespace)
                    self.assertEqual(["".join(p.itertext()) for p in paragraphs], expected.split("\n\n"))
        with core.connect(self.project) as db:
            self.assertEqual(core.page_text(db, 1), left)
            self.assertEqual(core.page_text(db, 2), right)
        chapter = core.add_chapter(self.project, 2, 0, "A new chapter")
        self.assertIn("dawn,\n\n# A new chapter\n\nwalking", core.preview_book(self.project)[0])
        core.set_chapter_decision(self.project, chapter, "rejected")
        self.assertEqual(core.preview_book(self.project)[0], expected)

    def test_paragraph_continuation_preserves_ambiguous_and_structured_boundaries(self):
        self.process(1, "Left.")
        self.process(2, "Right.")
        for left, right in (
            ("He stopped.", "walking away."),
            ("He asked?", "walking away."),
            ("He shouted!\u201d", "walking away."),
            ("He thought of", "Delilah that day."),
            ("The answer was:", "another question."),
            ("He saw", "- bread\n- wine"),
            ("- bread\n- wine", "walking away."),
            ("He saw", "## Another chapter"),
            ("## A heading", "walking away."),
            ("> A quotation", "walking away."),
            ("He saw", "> another quotation"),
            ("```\ncode\n```", "walking away."),
            ("He saw", "```\ncode\n```"),
            ("| Name | Value |\n| --- | --- |\n| one | two |", "walking away."),
            ("He saw", "| Name | Value |\n| --- | --- |\n| one | two |"),
            ("He saw\n\n", "walking away."),
            ("He saw", "\n\nwalking away."),
            ("He saw  \n", "walking away."),
            ("He saw\\\n", "walking away."),
            ("He saw<br>", "walking away."),
            ("He walked-", "away."),
        ):
            with self.subTest(left=left, right=right):
                with core.connect(self.project) as db:
                    db.executemany("UPDATE pages SET raw_text = ? WHERE number = ?", [(left, 1), (right, 2)])
                self.assertEqual(core.preview_book(self.project)[0], left + "\n\n" + right)
        with core.connect(self.project) as db:
            db.executemany("UPDATE pages SET raw_text = ? WHERE number = ?",
                           [("He was *very*", 1), ("*quiet* that day.", 2)])
        self.assertEqual(core.preview_book(self.project)[0], "He was *very* *quiet* that day.")

    def test_dialogue_continuation_requires_matching_quotes_without_a_new_speech(self):
        for left, right in (
            ('"Will you leave?', 'As for me, I will stay."'),
            ('She asked, "Will you leave?', 'I will stay," he replied.'),
            ("\u201cWill you leave?", "As for me, I will stay.\u201d"),
            ("\u201cWill you leave?", "I won't,\u201d she replied."),
            ('"Did he say \'leave\'?', 'As for me, I will stay."'),
            ("Earlier.\n\n\u201cWill you *leave*?", "As for me, I will **stay**.\u201d\n\nLater."),
        ):
            with self.subTest(left=left, right=right):
                self.assertTrue(core.continues_paragraph(left, right))
        for left, right in (
            ('"Will you leave?"', '"I will stay."'),
            ("\u201cWill you leave?\u201d", "As for me, I will stay.\u201d"),
            ('"I will speak at length.', '"As for me, I will stay."'),
            ("\u201cI will speak at length.", "\u201cAs for me, I will stay.\u201d"),
            ('"Will you leave?', 'As for me, I will stay.'),
            ("\u201cWill you leave?", 'As for me, I will stay."'),
            ("\u201cWill you leave?", "A new speaker said, \u201cI will stay.\u201d"),
            ('The board was 6".', 'Another board was 8".'),
            ("It wasn't safe.", "I'll stay."),
            ("Earlier: \u201cDone.\u201d\n\nWill you leave?", "As for me, I will stay.\u201d"),
            ("\u201cWill you leave?\n\n", "As for me, I will stay.\u201d"),
            ("\u201cWill you leave?", "\n\nAs for me, I will stay.\u201d"),
            ("\u201cWill you leave?  \n", "As for me, I will stay.\u201d"),
            ("\u201cWill you leave?", "## As for me, I will stay.\u201d"),
            ('The code was `"unfinished`.', 'Another value was `finished"`.'),
        ):
            with self.subTest(left=left, right=right):
                self.assertFalse(core.continues_paragraph(left, right))

    def test_dialogue_stays_one_paragraph_in_preview_saved_markdown_and_documents(self):
        left = "Before.\n\n\u201cWill you leave?"
        right = "As for me, I will stay.\u201d\n\nAfter."
        self.process(1, left)
        self.process(2, right)
        expected = left + " " + right
        self.assertEqual(core.preview_book(self.project)[0], expected)
        self.assertEqual((self.project / "book.md").read_text(encoding="utf-8"), expected + "\n")
        for format in ("docx", "odt"):
            with self.subTest(format=format):
                destination = self.root / f"dialogue.{format}"
                book_exports.export_book(self.project, destination, format)
                with zipfile.ZipFile(destination) as document:
                    if format == "docx":
                        namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                        content = ET.fromstring(document.read("word/document.xml"))
                        paragraphs = content.findall(".//w:body/w:p", namespace)
                    else:
                        namespace = {"office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
                                     "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0"}
                        content = ET.fromstring(document.read("content.xml"))
                        paragraphs = content.findall(".//office:text/text:p", namespace)
                    self.assertEqual(["".join(p.itertext()) for p in paragraphs], expected.split("\n\n"))
        with core.connect(self.project) as db:
            self.assertEqual(core.page_text(db, 1), left)
            self.assertEqual(core.page_text(db, 2), right)
        chapter = core.add_chapter(self.project, 2, 0, "New scene")
        self.assertIn("leave?\n\n# New scene\n\nAs for me", core.preview_book(self.project)[0])
        core.set_chapter_decision(self.project, chapter, "rejected")
        self.assertEqual(core.preview_book(self.project)[0], expected)

    def test_explicit_paragraph_decisions_are_persistent_reversible_and_stale_after_boundary_edits(self):
        self.process(1, "The end.")
        self.process(2, "A continuation.")
        self.assertEqual(core.preview_book(self.project)[0], "The end.\n\nA continuation.")
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "The end. A continuation.")
        self.assertEqual((self.project / "book.md").read_text(encoding="utf-8"),
                         "The end. A continuation.\n")
        core.save_page_edit(self.project, 2, "A continuation.", "Another continuation.")
        text, warnings = core.preview_book(self.project)
        self.assertEqual(text, "The end.\n\nAnother continuation.")
        self.assertTrue(any("paragraph decision needs review" in warning for warning in warnings))
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "The end. Another continuation.")
        core.set_paragraph_decision(self.project, 1, "separate")
        self.assertEqual(core.preview_book(self.project)[0], "The end.\n\nAnother continuation.")
        core.set_paragraph_decision(self.project, 1, "auto")
        with core.connect(self.project) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM paragraph_boundaries").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "Both adjacent pages"):
            core.set_paragraph_decision(self.project, 2, "continue")

    def test_paragraph_decisions_respect_chapters_and_word_join_decisions(self):
        self.process(1, "A broken-")
        self.process(2, "word follows.")
        with self.assertRaisesRegex(ValueError, "word join"):
            core.set_paragraph_decision(self.project, 1, "continue")
        core.set_join_decision(self.project, 1, "rejected")
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "A broken- word follows.")
        chapter = core.add_chapter(self.project, 2, 0, "Opening")
        text, warnings = core.preview_book(self.project)
        self.assertIn("broken-\n\n# Opening", text)
        self.assertTrue(any("paragraph continuation blocked" in warning for warning in warnings))
        with self.assertRaisesRegex(ValueError, "chapter boundary"):
            core.set_paragraph_decision(self.project, 1, "continue")
        core.set_chapter_decision(self.project, chapter, "rejected")
        core.set_join_decision(self.project, 1, "accepted")
        self.assertEqual(core.preview_book(self.project)[0], "A brokenword follows.")
        core.set_paragraph_decision(self.project, 1, "separate")
        text, warnings = core.preview_book(self.project)
        self.assertEqual(text, "A broken-\n\nword follows.")
        self.assertTrue(any("overrides accepted word join" in warning for warning in warnings))
        core.set_paragraph_decision(self.project, 1, "auto")
        self.assertEqual(core.preview_book(self.project)[0], "A brokenword follows.")

    def test_saved_layout_protects_identified_nonprose_without_guessing_on_missing_data(self):
        self.process(1, "He saw")
        self.process(2, "walking away.")
        self.assertEqual(core.preview_book(self.project)[0], "He saw walking away.")
        layout = {"children": [{"children": [
            {"block_type": "SectionHeader", "html": "<p>walking away.</p>"}
        ]}]}
        with core.connect(self.project) as db:
            db.execute("INSERT INTO page_layout VALUES (?, ?)", (2, json.dumps(layout)))
            self.assertEqual(core.automatic_paragraph_boundary(db, 1)[0], "separate")
        self.assertEqual(core.preview_book(self.project)[0], "He saw\n\nwalking away.")
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "He saw walking away.")
        core.set_paragraph_decision(self.project, 1, "auto")
        layout["children"][0]["children"][0]["html"] = "<p>different text</p>"
        with core.connect(self.project) as db:
            db.execute("UPDATE page_layout SET layout_json = ? WHERE page_number = 2", (json.dumps(layout),))
            self.assertEqual(core.automatic_paragraph_boundary(db, 1)[0], "continue")
        self.assertEqual(core.preview_book(self.project)[0], "He saw walking away.")
        layout["children"][0]["children"] = [
            {"block_type": "Picture", "html": "", "bbox": [0, 0, 100, 20]},
            {"block_type": "Text", "html": "<p>walking away.</p>", "bbox": [0, 30, 100, 50]},
        ]
        with core.connect(self.project) as db:
            db.execute("UPDATE page_layout SET layout_json = ? WHERE page_number = 2", (json.dumps(layout),))
        self.assertEqual(core.preview_book(self.project)[0], "He saw\n\nwalking away.")
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "He saw walking away.")

    def test_detected_indent_changes_automatic_only_while_matching_the_first_paragraph(self):
        self.process(1, "He saw")
        layout = {
            "scanconverter_first_line_indent": {"block_id": "first"},
            "children": [{"children": [
                {"id": "first", "block_type": "Text", "html": "<p>walking away.</p>"}
            ]}],
        }
        core.process_page(self.project, 2, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("walking away.", "raw", layout=json.dumps(layout))))
        with core.connect(self.project) as db:
            self.assertTrue(core.detected_first_line_indent(db, 2, core.page_text(db, 2)))
            self.assertEqual(core.automatic_paragraph_boundary(db, 1)[0], "separate")
        self.assertEqual(core.preview_book(self.project)[0], "He saw\n\nwalking away.")
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "He saw walking away.")
        core.set_paragraph_decision(self.project, 1, "auto")
        core.save_page_edit(self.project, 2, "walking away.", "walking onward.")
        with core.connect(self.project) as db:
            self.assertFalse(core.detected_first_line_indent(db, 2, core.page_text(db, 2)))
        self.assertEqual(core.preview_book(self.project)[0], "He saw walking onward.")
        core.undo_page_edit(self.project, 2)
        self.assertEqual(core.preview_book(self.project)[0], "He saw\n\nwalking away.")

    def test_detected_indent_does_not_override_an_accepted_word_join(self):
        self.process(1, "A broken-")
        layout = {
            "scanconverter_first_line_indent": {"block_id": "first"},
            "children": [{"children": [
                {"id": "first", "block_type": "Text", "html": "<p>word follows.</p>"}
            ]}],
        }
        core.process_page(self.project, 2, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("word follows.", "raw", layout=json.dumps(layout))))
        core.set_join_decision(self.project, 1, "accepted")
        with core.connect(self.project) as db:
            self.assertTrue(core.detected_first_line_indent(db, 2, core.page_text(db, 2)))
            self.assertEqual(core.automatic_paragraph_boundary(db, 1)[0], "word")
        self.assertEqual(core.preview_book(self.project)[0], "A brokenword follows.")
        core.set_paragraph_decision(self.project, 1, "separate")
        self.assertEqual(core.preview_book(self.project)[0], "A broken-\n\nword follows.")

    def test_explicit_paragraph_decision_reaches_real_document_export(self):
        self.process(1, "First sentence.")
        self.process(2, "Second sentence.")
        core.set_paragraph_decision(self.project, 1, "continue")
        destination = self.root / "manual.docx"
        book_exports.export_book(self.project, destination, "docx")
        with zipfile.ZipFile(destination) as document:
            namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            content = ET.fromstring(document.read("word/document.xml"))
            paragraphs = content.findall(".//w:body/w:p", namespace)
            self.assertEqual(["".join(p.itertext()) for p in paragraphs], ["First sentence. Second sentence."])

    def test_old_workspace_gains_paragraph_boundary_storage(self):
        self.process(1, "First.")
        self.process(2, "Second.")
        with core.connect(self.project) as db:
            db.execute("DROP TABLE paragraph_boundaries")
        self.assertEqual(core.preview_book(self.project)[0], "First.\n\nSecond.")
        core.set_paragraph_decision(self.project, 1, "continue")
        self.assertEqual(core.preview_book(self.project)[0], "First. Second.")

    def test_document_conversion_does_not_fetch_images_from_markdown(self):
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            self.process(1, f"![scan](http://127.0.0.1:{server.server_port}/scan.png)")
            self.process(2, "End")
            for format in ("docx", "odt"):
                with self.subTest(format=format):
                    destination = self.root / f"export.{format}"
                    destination.write_bytes(b"previous export")
                    with self.assertRaisesRegex(ValueError, "conversion failed"):
                        book_exports.export_book(self.project, destination, format)
                    self.assertEqual(destination.read_bytes(), b"previous export")
            self.assertEqual(requests, [])
            self.assertFalse(list(self.project.glob(".convert-*")))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
