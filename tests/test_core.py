import io
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from spellchecker import SpellChecker

import core
from marker_backend import first_line_indent, furniture_ranges, layout_chapters


class Checker:
    def unknown(self, words):
        return set(words) & {"quik"}

    def correction(self, word):
        return "quick" if word == "quik" else None


class ScanConverterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-")
        self.root = Path(self.tmp.name)
        self.patch = patch.object(core, "WORKSPACES", self.root / "workspaces")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def archive(self, entries):
        path = self.root / "book.cbz"
        image = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(image, format="PNG")
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in entries:
                item = zipfile.ZipInfo("entry")
                item.filename = name
                archive.writestr(item, image.getvalue() if content is None else content)
        return path

    def project(self):
        source = self.archive([("page10.png", None), ("page2.png", None), ("notes.txt", b"note")])
        inventory = core.inspect_archive(source)
        return core.create_project(source, inventory, 1, 2)

    def pdf(self):
        source = self.root / "book.pdf"
        document = core.pdfium.PdfDocument.new()
        try:
            for width, height in ((72, 144), (144, 72), (72, 72)):
                page = document.new_page(width, height)
                page.close()
            document.save(str(source))
        finally:
            document.close()
        return source

    def test_detects_clear_first_line_indent_and_abstains_when_unclear(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with zipfile.ZipFile(fixture) as archive:
            image = Image.open(io.BytesIO(archive.read("page-006.png"))).convert("RGB")
        blocks = [
            {"id": "first", "block_type": "Text", "bbox": [29, 246, 545, 385]},
            {"id": "next", "block_type": "Text", "bbox": [29, 389, 545, 570]},
        ]
        layout = {"children": [{"bbox": [0, 0, image.width, image.height], "children": blocks}]}
        self.assertEqual(first_line_indent(image, layout), {"block_id": "first"})
        enlarged = image.resize((image.width * 4, image.height * 4))
        self.assertEqual(first_line_indent(enlarged, layout), {"block_id": "first"})

        unindented = image.copy()
        line = image.crop((49, 246, 545, 270))
        unindented.paste("white", (29, 246, 545, 270))
        unindented.paste(line, (29, 246))
        self.assertIsNone(first_line_indent(unindented, layout))
        self.assertIsNone(first_line_indent(Image.new("RGB", image.size, "white"), layout))
        blocks[0]["block_type"] = "SectionHeader"
        self.assertIsNone(first_line_indent(image, layout))
        blocks[0]["block_type"] = "Text"
        blocks[0]["bbox"] = [49, 60, 120, 81]
        self.assertIsNone(first_line_indent(image, layout))

    def test_zip_import_uses_owned_copy_and_archive_safety_checks(self):
        source = self.archive([("page10.png", None), ("page2.png", None), ("notes.txt", b"note")])
        source = source.rename(self.root / "book.ZIP")
        inventory = core.inspect_source(source)
        self.assertEqual(inventory.pages, ["page2.png", "page10.png"])
        self.assertEqual(inventory.ignored, ["notes.txt"])
        project = core.create_project(source, inventory, 2, 2)
        source.unlink()
        self.assertEqual(core.page_image(project, "page10.png").size, (20, 20))
        with core.connect(project) as db:
            self.assertEqual([(row["number"], row["entry"]) for row in db.execute("SELECT * FROM pages")],
                             [(2, "page10.png")])
            self.assertEqual(dict(db.execute("SELECT key, value FROM metadata"))["source_name"], "book.ZIP")
        unsafe = self.archive([("../page.png", None)]).rename(self.root / "unsafe.zip")
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            core.inspect_source(unsafe)

    def test_high_bit_depth_grayscale_pages_are_scaled_not_clipped(self):
        gradient = [x * 257 for x in range(256)] * 8
        entries = []
        for name, mode, image_format in (("page1.png", "I;16", "PNG"), ("page2.tiff", "I;16", "TIFF"),
                                         ("page3.tiff", "I;16B", "TIFF"), ("page4.tiff", "I", "TIFF")):
            image = Image.new(mode, (256, 8))
            image.putdata(gradient)
            data = io.BytesIO()
            image.save(data, format=image_format)
            entries.append((name, data.getvalue()))
        project = core.create_project(self.archive(entries), core.inspect_archive(self.root / "book.cbz"), 1, 4)
        for name, _ in entries:
            page = core.page_image(project, name)
            self.assertEqual(page.mode, "RGB")
            self.assertEqual([page.getpixel((x, 0)) for x in (0, 1, 128, 255)],
                             [(0, 0, 0), (1, 1, 1), (128, 128, 128), (255, 255, 255)], name)
        wide = Image.new("I", (3, 1))
        wide.putdata([-2 ** 31, 0, 2 ** 31 - 1])
        self.assertEqual(list(core.eight_bit(wide).getdata()), [0, 128, 255])
        small = Image.new("I", (2, 1))
        small.putdata([0, 200])
        self.assertEqual(list(core.eight_bit(small).getdata()), [0, 200])

    def test_macos_metadata_entries_are_ignored_not_pages(self):
        source = self.archive([
            ("__MACOSX/book/._001.png", b"\x00\x05\x16\x07"), ("__macosx/deep/real.png", None),
            ("book/._002.png", b"\x00\x05\x16\x07"), ("book/001.png", None), ("book/002.png", None),
        ]).rename(self.root / "finder.zip")
        inventory = core.inspect_source(source)
        self.assertEqual(inventory.pages, ["book/001.png", "book/002.png"])
        self.assertEqual(sorted(inventory.ignored),
                         ["__MACOSX/book/._001.png", "__macosx/deep/real.png", "book/._002.png"])
        folder = self.root / "exfat"
        folder.mkdir()
        Image.new("RGB", (10, 10)).save(folder / "001.png")
        (folder / "._001.png").write_bytes(b"\x00\x05\x16\x07")
        inventory = core.inspect_source(folder)
        self.assertEqual(inventory.pages, ["001.png"])
        self.assertEqual(inventory.ignored, ["._001.png"])

    def test_image_folder_natural_order_formats_and_owned_snapshot(self):
        source = self.root / "Scans.edition"
        source.mkdir()
        for filename, color in (("page10.tiff", "blue"), ("page2.JPG", "red"), ("page1.png", "green")):
            Image.new("RGB", (20, 30), color).save(source / filename)
        (source / "notes.txt").write_text("not a page", encoding="utf-8")
        (source / "extras").mkdir()
        Image.new("RGB", (10, 10)).save(source / "extras" / "ignored.png")
        inventory = core.inspect_source(source)
        self.assertEqual(inventory.pages, ["page1.png", "page2.JPG", "page10.tiff"])
        self.assertEqual(inventory.ignored, ["extras", "notes.txt"])
        project = core.create_project(source, inventory, 2, 3)
        for filename in inventory.pages:
            (source / filename).unlink()
        self.assertEqual(core.page_image(project, "page10.tiff").getpixel((0, 0)), (0, 0, 255))
        self.assertEqual(core.page_image(project, "page2.JPG").size, (20, 30))
        with core.connect(project) as db:
            metadata = dict(db.execute("SELECT key, value FROM metadata"))
            self.assertEqual(metadata["project_name"], "Scans.edition")
            self.assertEqual(metadata["source_type"], "archive")
            self.assertEqual([row["number"] for row in db.execute("SELECT * FROM pages ORDER BY number")], [2, 3])
        with zipfile.ZipFile(project / "source.cbz") as archive:
            self.assertEqual(archive.namelist(), inventory.pages)

    def test_pdf_import_renders_only_requested_page_and_retains_source_numbers(self):
        source = self.pdf()
        with patch.object(core.pdfium.PdfPage, "render", side_effect=AssertionError("Eager PDF rendering")):
            inventory = core.inspect_source(source)
            self.assertEqual(inventory.pages, ["Page 1", "Page 2", "Page 3"])
            project = core.create_project(source, inventory, 2, 2)
        source.unlink()
        with patch.object(core.pdfium.PdfPage, "render", autospec=True,
                          side_effect=core.pdfium.PdfPage.render) as render:
            image = core.page_image(project, "Page 2")
        render.assert_called_once()
        self.assertEqual(image.size, (400, 200))
        self.assertEqual(image.mode, "RGB")
        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
        seen = []

        def recognize(image, project):
            seen.append(image.size)
            return core.OcrResult("the quik fox", "pdf result")

        core.process_page(project, 2, Checker(), types.SimpleNamespace(recognize=recognize))
        self.assertEqual(seen, [(400, 200)])
        with core.connect(project) as db:
            page = db.execute("SELECT * FROM pages").fetchone()
            self.assertEqual((page["number"], page["entry"], page["status"]), (2, "Page 2", "complete"))
            self.assertEqual(core.project_source_path(project, db), project / "source.pdf")
            suggestion = db.execute("SELECT id FROM suggestions").fetchone()[0]
        core.set_decision(project, suggestion, "accepted")
        self.assertEqual(core.preview_book(project), ("the quick fox", []))
        with self.assertRaisesRegex(ValueError, "Invalid PDF page reference"):
            core.page_image(project, "page2.png")
        with self.assertRaisesRegex(ValueError, "missing"):
            core.page_image(project, "Page 4")

    def test_pdf_invalid_encrypted_and_oversized_inputs_are_explicit_errors(self):
        source = self.pdf()
        with patch.object(core.pdfium_raw, "FPDF_GetSecurityHandlerRevision", return_value=4):
            with self.assertRaisesRegex(ValueError, "Encrypted PDFs"):
                core.inspect_source(source)
        with patch.object(core, "MAX_ARCHIVE_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "PDF exceeds"):
                core.inspect_source(source)
        project = core.create_project(source, core.inspect_source(source), 1, 1)
        with patch.object(core, "MAX_PIXELS", 10), \
             patch.object(core.pdfium.PdfPage, "render") as render:
            core.process_page(project, 1, Checker(), types.SimpleNamespace(
                recognize=lambda *args: self.fail("Oversized PDF reached OCR")))
        render.assert_not_called()
        with core.connect(project) as db:
            page = db.execute("SELECT status, error FROM pages").fetchone()
            self.assertEqual(page["status"], "failed")
            self.assertIn("pixel limit", page["error"])
        source.write_bytes(b"not a pdf")
        with self.assertRaisesRegex(ValueError, "Cannot read PDF"):
            core.inspect_source(source)
        with self.assertRaisesRegex(ValueError, "PDF, CBZ, ZIP"):
            core.inspect_source(self.root / "book.7z")

    def test_folder_limits_changes_and_multiframe_images_are_not_silently_accepted(self):
        source = self.root / "scans"
        source.mkdir()
        with self.assertRaisesRegex(ValueError, "no supported page"):
            core.inspect_source(source)
        image = Image.new("RGB", (10, 10))
        image.save(source / "page1.png")
        with patch.object(core, "MAX_PAGE_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "size limits"):
                core.inspect_source(source)
        inventory = core.inspect_source(source)
        image.save(source / "page2.png")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            core.create_project(source, inventory, 1, 1)
        image.save(source / "page3.tiff", save_all=True, append_images=[image])
        project = core.create_project(source, core.inspect_source(source), 3, 3)
        core.process_page(project, 3, Checker(), types.SimpleNamespace(
            recognize=lambda *args: self.fail("Multi-frame image reached OCR")))
        with core.connect(project) as db:
            page = db.execute("SELECT status, error FROM pages").fetchone()
            self.assertEqual(page["status"], "failed")
            self.assertIn("Multi-frame", page["error"])

    def test_legacy_cbz_project_without_source_type_still_loads(self):
        project = self.project()
        with core.connect(project) as db:
            db.execute("DELETE FROM metadata WHERE key = 'source_type'")
        self.assertEqual(core.page_image(project, "page2.png").size, (20, 20))

    def test_preflight_order_and_unsafe_names(self):
        source = self.archive([("page10.png", None), ("page2.png", None), ("notes.txt", b"note")])
        inventory = core.inspect_archive(source)
        self.assertEqual(inventory.pages, ["page2.png", "page10.png"])
        self.assertEqual(inventory.ignored, ["notes.txt"])
        for unsafe in ("../page.png", "C:/page.png", "/page.png", "folder\\page.png"):
            with self.subTest(unsafe=unsafe):
                with self.assertRaisesRegex(ValueError, "Unsafe"):
                    core.inspect_archive(self.archive([(unsafe, None)]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            core.inspect_archive(self.archive([("Page.png", None), ("page.png", None)]))

    def test_owned_source_and_page_range(self):
        source = self.archive([("page1.png", None), ("page2.png", None)])
        inventory = core.inspect_archive(source)
        project = core.create_project(source, inventory, 2, 2)
        source.unlink()
        with core.connect(project) as db:
            pages = db.execute("SELECT * FROM pages").fetchall()
        self.assertEqual([(p["number"], p["entry"]) for p in pages], [(2, "page2.png")])
        self.assertEqual(core.page_image(project, pages[0]["entry"]).size, (20, 20))

    def test_failed_creation_removes_only_its_own_workspace(self):
        source = self.archive([("page1.png", None), ("page2.png", None)])
        inventory = core.inspect_archive(source)
        kept = core.create_project(source, inventory, 1, 2)
        with patch.object(core, "ensure_page_edit_tables", side_effect=core.sqlite3.OperationalError("disk full")):
            with self.assertRaisesRegex(core.sqlite3.OperationalError, "^disk full$"):
                core.create_project(source, inventory, 1, 2)
        changed = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with self.assertRaisesRegex(ValueError, "Source changed during import"):
            core.create_project(changed, inventory, 1, 2)
        self.assertEqual(list(core.WORKSPACES.iterdir()), [kept])
        self.assertTrue((kept / "project.sqlite3").is_file())

    def test_project_name_is_saved_and_workspace_is_safe_and_unique(self):
        source = self.archive([("page.png", None)])
        inventory = core.inspect_archive(source)
        first = core.create_project(source, inventory, 1, 1, "CON: edition / 1")
        second = core.create_project(source, inventory, 1, 1, "CON: edition / 1")
        self.assertNotEqual(first, second)
        self.assertTrue(first.name.startswith("CON_ edition _ 1-"))
        with core.connect(first) as db:
            metadata = dict(db.execute("SELECT key, value FROM metadata").fetchall())
        self.assertEqual(metadata["project_name"], "CON: edition / 1")
        self.assertEqual(metadata["source_name"], "book.cbz")
        reserved = core.create_project(source, inventory, 1, 1, "CON.txt")
        self.assertTrue(reserved.name.startswith("_CON.txt-"))
        default = core.create_project(source, inventory, 1, 1)
        self.assertTrue(default.name.startswith("book-"))
        with core.connect(default) as db:
            self.assertEqual(db.execute(
                "SELECT value FROM metadata WHERE key = 'project_name'"
            ).fetchone()[0], "book")
        before = set(core.WORKSPACES.iterdir())
        for invalid in (" ", "...", "bad\nname"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "project name"):
                    core.create_project(source, inventory, 1, 1, invalid)
        self.assertEqual(set(core.WORKSPACES.iterdir()), before)

    def test_processing_decisions_reopen_and_retry(self):
        project = self.project()
        manager = types.SimpleNamespace(recognize=lambda *args: core.OcrResult(
            markdown="the quik fox and quik dog", raw="raw layout"
        ))
        checker = Checker()
        core.process_page(project, 1, checker, manager)
        with core.connect(project) as db:
            page = db.execute("SELECT * FROM pages WHERE number = 1").fetchone()
            suggestions = db.execute("SELECT * FROM suggestions ORDER BY start").fetchall()
        self.assertEqual(page["status"], "complete")
        self.assertEqual(page["raw_response"], "raw layout")
        self.assertEqual(len(suggestions), 2)
        core.set_decision(project, suggestions[0]["id"], "accepted")
        core.set_decision(project, suggestions[1]["id"], "rejected")
        with core.connect(project) as db:
            reopened = db.execute("SELECT * FROM suggestions ORDER BY start").fetchall()
        self.assertEqual(core.reviewed_text(page["raw_text"], reopened), "the quick fox and quik dog")
        core.set_decision(project, suggestions[0]["id"], "pending")
        with core.connect(project) as db:
            reopened = db.execute("SELECT * FROM suggestions ORDER BY start").fetchall()
        self.assertEqual(core.reviewed_text(page["raw_text"], reopened), page["raw_text"])
        with self.assertRaisesRegex(ValueError, "already complete"):
            core.process_page(project, 1, checker, manager)
        bad = types.SimpleNamespace(recognize=lambda *args: (_ for _ in ()).throw(RuntimeError("model error")))
        core.process_page(project, 2, checker, bad)
        with core.connect(project) as db:
            failed = db.execute("SELECT status, error FROM pages WHERE number = 2").fetchone()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("model error", failed["error"])
        core.process_page(project, 2, checker, manager)
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT status FROM pages WHERE number = 2").fetchone()[0], "complete")
            self.assertEqual(db.execute("SELECT count(*) FROM suggestions WHERE page_number = 1").fetchone()[0], 2)

    def test_spelling_recheck_preserves_decisions_edits_and_removals(self):
        project = self.project()
        text = "quik quik quik hello FOOTER"
        manager = types.SimpleNamespace(recognize=lambda *args: core.OcrResult(
            text, "raw", ((text.index("FOOTER"), len(text)),)
        ))
        core.process_page(project, 1, Checker(), manager)
        with core.connect(project) as db:
            ids = [row["id"] for row in db.execute(
                "SELECT id FROM suggestions WHERE replacement != '' ORDER BY start"
            )]
        core.set_decision(project, ids[0], "accepted")
        core.set_decision(project, ids[1], "rejected")
        core.save_page_edit(project, 1, "quick quik quik hello ", "quick quik quik world ")
        def recheck(raw):
            spans = [(m.start(), m.end(), m.group(), "quick") for m in core.WORD.finditer(raw)
                     if m.group() == "quik"]
            return spans + [(raw.index("hello"), raw.index("hello") + 5, "hello", "hullo"),
                            (raw.index("FOOTER"), len(raw), "FOOTER", "FOOT")]
        core.recheck_page_spelling(project, 1, recheck)
        with core.connect(project) as db:
            rows = db.execute("SELECT * FROM suggestions ORDER BY start").fetchall()
            self.assertEqual([(r["original"], r["status"]) for r in rows],
                             [("quik", "accepted"), ("quik", "rejected"), ("quik", "pending"),
                              ("he", "accepted"), ("lo", "accepted"), ("FOOTER", "accepted")])
            self.assertEqual(core.page_text(db, 1), "quick quik quik world ")
        self.assertEqual(rows[0]["id"], ids[0])
        self.assertEqual(rows[1]["id"], ids[1])

    def test_recheck_is_atomic_and_unknown_replacement_requires_manual_correction(self):
        project = self.project()
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("quik mystery", "raw")))
        with self.assertRaisesRegex(ValueError, "Invalid spelling span"):
            core.recheck_page_spelling(project, 1, lambda text: [(0, 4, "wrong", "right")])
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT original FROM suggestions").fetchone()[0], "quik")
        core.recheck_page_spelling(project, 1, lambda text: [(5, 12, "mystery", None)])
        with core.connect(project) as db:
            suggestion = db.execute("SELECT * FROM suggestions").fetchone()
            self.assertEqual((suggestion["original"], suggestion["replacement"], suggestion["no_replacement"]),
                             ("mystery", "mystery", 1))
            suggestion_id = suggestion["id"]
        with self.assertRaisesRegex(ValueError, "No replacement"):
            core.set_decision(project, suggestion_id, "accepted")
        core.set_custom_correction(project, suggestion_id, "mistery")
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "quik mistery")
        core.set_decision(project, suggestion_id, "pending")
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "quik mystery")
            self.assertEqual(db.execute("SELECT replacement FROM suggestions").fetchone()[0], "mystery")

    def test_recheck_does_not_suggest_raw_word_changed_by_adjacent_page_edit(self):
        project = self.project()
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("the word", "raw")))
        core.save_page_edit(project, 1, "the word", "the sword")
        core.recheck_page_spelling(project, 1, lambda text: [(4, 8, "word", "ward")])
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "the sword")
            self.assertEqual(db.execute(
                "SELECT count(*) FROM suggestions WHERE status = 'pending'"
            ).fetchone()[0], 0)

    def test_dictionary_edits_detect_concurrent_changes(self):
        project = self.project()
        core.save_dictionary(project, ["Name"])
        core.save_dictionary(project, ["Name", "Other"])
        with self.assertRaisesRegex(ValueError, "changed while editing"):
            core.save_dictionary(project, ["Name", "Third"], expected=["Name"])
        with core.connect(project) as db:
            self.assertEqual(set(core.dictionary_words(db)), {"name", "other"})

    def test_custom_correction_persists_and_undo_restores_suggestion(self):
        project = self.project()
        results = iter([core.OcrResult("the quik fox", "one"), core.OcrResult("end", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        for number in (1, 2):
            core.process_page(project, number, Checker(), manager)
        with core.connect(project) as db:
            suggestion_id = db.execute("SELECT id FROM suggestions").fetchone()[0]
            db.execute("DROP TABLE suggestion_originals")
        core.set_custom_correction(project, suggestion_id, "quirk")
        self.assertEqual(core.preview_book(project)[0], "the quirk fox end")
        core.set_custom_correction(project, suggestion_id, "quickly")
        with core.connect(project) as db:
            original = db.execute(
                "SELECT replacement FROM suggestion_originals WHERE suggestion_id = ?", (suggestion_id,)
            ).fetchone()[0]
            self.assertEqual(original, "quick")
            self.assertEqual(db.execute("SELECT raw_text FROM pages WHERE number = 1").fetchone()[0], "the quik fox")
        core.set_decision(project, suggestion_id, "rejected")
        self.assertEqual(core.preview_book(project)[0], "the quik fox end")
        core.set_decision(project, suggestion_id, "accepted")
        self.assertEqual(core.preview_book(project)[0], "the quickly fox end")
        core.set_decision(project, suggestion_id, "pending")
        with core.connect(project) as db:
            suggestion = db.execute("SELECT * FROM suggestions WHERE id = ?", (suggestion_id,)).fetchone()
            self.assertEqual((suggestion["replacement"], suggestion["status"]), ("quick", "pending"))
            self.assertIsNone(db.execute(
                "SELECT 1 FROM suggestion_originals WHERE suggestion_id = ?", (suggestion_id,)
            ).fetchone())
        self.assertEqual(core.preview_book(project)[0], "the quik fox end")

    def test_custom_correction_rejects_invalid_or_unsafe_suggestions(self):
        project = self.project()
        full = "HEADER\n\nwouldn't quik"
        manager = types.SimpleNamespace(recognize=lambda *args: core.OcrResult(
            full, "raw", ((0, len("HEADER\n\n")),)
        ))
        core.process_page(project, 1, Checker(), manager)
        with core.connect(project) as db:
            removal = db.execute("SELECT id FROM suggestions WHERE replacement = ''").fetchone()[0]
            spelling = db.execute("SELECT id FROM suggestions WHERE replacement != ''").fetchone()[0]
            start = full.index("wouldn")
            stale = db.execute(
                "INSERT INTO suggestions (page_number, start, end, original, replacement) "
                "VALUES (1, ?, ?, 'wouldn', 'would')", (start, start + len("wouldn"))
            ).lastrowid
        for value in ("", "  ", "word\nmore"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "nonempty correction"):
                core.set_custom_correction(project, spelling, value)
        with self.assertRaisesRegex(ValueError, "automatic removal"):
            core.set_custom_correction(project, removal, "header")
        with self.assertRaisesRegex(ValueError, "apostrophe"):
            core.set_custom_correction(project, stale, "wouldn't")
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT replacement FROM suggestions WHERE id = ?", (spelling,)).fetchone()[0],
                             "quick")
            self.assertEqual(db.execute("SELECT count(*) FROM suggestion_originals").fetchone()[0], 0)

    def test_custom_correction_marks_existing_word_join_stale(self):
        project = self.project()
        results = iter([core.OcrResult("It was quik-", "one"), core.OcrResult("ly done.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        for number in (1, 2):
            core.process_page(project, number, Checker(), manager)
        core.set_join_decision(project, 1, "accepted")
        with core.connect(project) as db:
            suggestion_id = db.execute("SELECT id FROM suggestions").fetchone()[0]
        core.set_custom_correction(project, suggestion_id, "quick")
        text, warnings = core.preview_book(project)
        self.assertEqual(text, "It was quick-\n\nly done.")
        self.assertIn("boundary changed", warnings[0])

    def test_page_edit_rejoins_word_and_undo_restores_suggestions(self):
        project = self.project()
        raw = "pente-conters and quik then quik"
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult(raw, "raw")))
        with core.connect(project) as db:
            for word in ("pente", "conters"):
                start = raw.index(word)
                db.execute(
                    "INSERT INTO suggestions (page_number, start, end, original, replacement) VALUES (1, ?, ?, ?, ?)",
                    (start, start + len(word), word, word + "x"),
                )
            quick_ids = [row[0] for row in db.execute(
                "SELECT id FROM suggestions WHERE original = 'quik' ORDER BY start"
            )]
        core.set_decision(project, quick_ids[0], "accepted")
        before = "pente-conters and quick then quik"
        edited = "penteconters and quick then quik"
        self.assertTrue(core.save_page_edit(project, 1, before, edited))
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), edited)
            self.assertEqual(db.execute("SELECT raw_text FROM pages WHERE number = 1").fetchone()[0], raw)
            states = dict(db.execute("SELECT original, status FROM suggestions WHERE original IN ('pente', 'conters')"))
            self.assertEqual(states, {"pente": "superseded", "conters": "superseded"})
            self.assertEqual([row[0] for row in db.execute(
                "SELECT status FROM suggestions WHERE id IN (?, ?) ORDER BY start", quick_ids
            )], ["accepted", "pending"])
            fragment = db.execute("SELECT id FROM suggestions WHERE original = 'pente'").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "Undo page edit"):
            core.set_decision(project, fragment, "accepted")
        core.undo_page_edit(project, 1)
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), before)
            self.assertEqual([row[0] for row in db.execute(
                "SELECT status FROM suggestions WHERE original IN ('pente', 'conters') ORDER BY start"
            )], ["pending", "pending"])

    def test_page_edits_preserve_unrelated_decisions_and_undo_in_order(self):
        project = self.project()
        raw = "quik middle quik"
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult(raw, "raw")))
        with core.connect(project) as db:
            ids = [row[0] for row in db.execute("SELECT id FROM suggestions ORDER BY start")]
        core.set_decision(project, ids[0], "accepted")
        core.save_page_edit(project, 1, "quick middle quik", "quicker middle quik!")
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "quicker middle quik!")
        core.set_decision(project, ids[1], "rejected")
        core.save_page_edit(project, 1, "quicker middle quik!", "quicker middle quik!!")
        core.undo_page_edit(project, 1)
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "quicker middle quik!")
        core.undo_page_edit(project, 1)
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "quick middle quik")
            self.assertEqual([row[0] for row in db.execute("SELECT status FROM suggestions ORDER BY start")],
                             ["accepted", "rejected"])
        with self.assertRaisesRegex(ValueError, "no saved edit"):
            core.undo_page_edit(project, 1)
        with self.assertRaisesRegex(ValueError, "changed while editing"):
            core.save_page_edit(project, 1, raw, "different")

    def test_page_edit_rechecks_chapter_positions_and_page_joins(self):
        project = self.project()
        results = iter([core.OcrResult("The promulga-", "one"), core.OcrResult("tion continued.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        for number in (1, 2):
            core.process_page(project, number, SpellChecker(), manager)
        chapter_id = core.add_chapter(project, 2, 8, "Continuation")
        core.save_page_edit(project, 2, "tion continued.", "tions continued.")
        with core.connect(project) as db:
            chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            self.assertEqual(core.chapter_position(db, chapter), 9)
        text, warnings = core.preview_book(project)
        self.assertIn("promulga-", text)
        self.assertTrue(any("boundary changed" in warning for warning in warnings))
        core.save_page_edit(project, 2, "tions continued.", "tions XYZ.")
        with core.connect(project) as db:
            chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            self.assertIsNone(core.chapter_position(db, chapter))
        core.undo_page_edit(project, 2)
        core.undo_page_edit(project, 2)
        with core.connect(project) as db:
            chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            self.assertEqual(core.chapter_position(db, chapter), 8)

    def test_insertion_at_chapter_anchor_is_flagged_until_undo(self):
        project = self.project()
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("Chapter\nBody", "raw")))
        chapter_id = core.add_chapter(project, 1, 0, "Opening")
        core.save_page_edit(project, 1, "Chapter\nBody", "Introduction\nChapter\nBody")
        with core.connect(project) as db:
            chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            self.assertIsNone(core.chapter_position(db, chapter))
        with self.assertRaisesRegex(ValueError, "cannot be mapped at this insertion"):
            core.add_chapter(project, 1, 0, "Other")
        core.undo_page_edit(project, 1)
        with core.connect(project) as db:
            chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            self.assertEqual(core.chapter_position(db, chapter), 0)

    def test_page_edit_supports_unicode_multiline_and_empty_pages(self):
        project = self.project()
        raw = "Emoji \U0001f600\nquik"
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult(raw, "raw")))
        self.assertFalse(core.save_page_edit(project, 1, raw, raw))
        edited = "New \U0001f600\n\nline"
        core.save_page_edit(project, 1, raw, edited)
        core.save_page_edit(project, 1, edited, "")
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), "")
        core.undo_page_edit(project, 1)
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), edited)
        core.undo_page_edit(project, 1)
        with core.connect(project) as db:
            self.assertEqual(core.page_text(db, 1), raw)

    def test_truncation_and_invalid_images_fail_visibly(self):
        project = self.project()
        manager = types.SimpleNamespace(recognize=lambda *args: (_ for _ in ()).throw(
            RuntimeError("Surya output may be truncated")
        ))
        core.process_page(project, 1, Checker(), manager)
        with core.connect(project) as db:
            result = db.execute("SELECT status, error FROM pages WHERE number = 1").fetchone()
        self.assertEqual(result["status"], "failed")
        self.assertIn("truncated", result["error"])
        invalid = self.archive([("broken.png", b"not an image")])
        bad_project = core.create_project(invalid, core.inspect_archive(invalid), 1, 1)
        core.process_page(bad_project, 1, Checker(), manager)
        with core.connect(bad_project) as db:
            result = db.execute("SELECT status, error FROM pages").fetchone()
        self.assertEqual(result["status"], "failed")
        self.assertIn("Cannot read page image", result["error"])

    def test_corrupt_suggestion_cannot_change_wrong_text(self):
        proposal = {"status": "accepted", "start": 0, "end": 3, "original": "cat", "replacement": "dog"}
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            core.reviewed_text("rat", [proposal])

    def test_spelling_checks_apostrophe_words_as_whole_tokens(self):
        text = ("wouldn't wouldn\u2019t don't don\u2019t shouldn't "
                "wouldn\u2019t've Wouldn't wouldn'T woudln't woudln\u2019t")
        proposals = core.candidates(text, SpellChecker())
        self.assertEqual([(original, replacement) for _, _, original, replacement in proposals],
                         [("woudln't", "wouldn't"), ("woudln\u2019t", "wouldn\u2019t")])
        self.assertTrue(all(text[start:end] == original for start, end, original, _ in proposals))
        normal = core.candidates("'quik' and quik", Checker())
        self.assertEqual([(original, replacement) for _, _, original, replacement in normal],
                         [("quik", "quick"), ("quik", "quick")])

    def test_old_partial_apostrophe_suggestions_cannot_be_accepted(self):
        project = self.project()
        text = "wouldn't shouldn\u2019t"
        with core.connect(project) as db:
            db.execute("UPDATE pages SET status = 'complete', raw_text = ? WHERE number = 1", (text,))
            db.execute("UPDATE pages SET status = 'complete', raw_text = 'end' WHERE number = 2")
            for original, replacement, status in (
                    ("wouldn", "would", "pending"), ("shouldn", "should", "accepted")):
                start = text.index(original)
                db.execute(
                    "INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                    "VALUES (1, ?, ?, ?, ?, ?)",
                    (start, start + len(original), original, replacement, status),
                )
            pending, accepted = db.execute("SELECT id FROM suggestions ORDER BY start").fetchall()
        with self.assertRaisesRegex(ValueError, "splits a word at an apostrophe"):
            core.set_decision(project, pending["id"], "accepted")
        preview, warnings = core.preview_book(project)
        self.assertIn("should\u2019t", preview)
        self.assertIn("apostrophe word", warnings[0])
        core.set_decision(project, accepted["id"], "rejected")
        core.set_decision(project, pending["id"], "rejected")
        preview, warnings = core.preview_book(project)
        self.assertIn(text, preview)
        self.assertEqual(warnings, [])
        self.assertFalse(core.splits_apostrophe_word("'quoted'", 1, 7))
        self.assertTrue(core.splits_apostrophe_word("rock'nroll", 5, 10))

    def test_auto_removals_and_spelling_decisions_are_independent(self):
        project = self.project()
        full = "quik HEADER\n\nthe quik fox\n\n42"
        clean = "the quik fox"
        manager = types.SimpleNamespace(recognize=lambda *args: core.OcrResult(
            full, "original model output", furniture_ranges(full, clean)
        ))
        core.process_page(project, 1, Checker(), manager)
        with core.connect(project) as db:
            page = db.execute("SELECT * FROM pages WHERE number = 1").fetchone()
            suggestions = db.execute("SELECT * FROM suggestions ORDER BY start, id").fetchall()
        removals = [item for item in suggestions if item["replacement"] == ""]
        corrections = [item for item in suggestions if item["replacement"] != ""]
        self.assertEqual(len(removals), 2)
        self.assertEqual(len(corrections), 1)
        self.assertTrue(all(item["status"] == "accepted" for item in removals))
        self.assertEqual(core.reviewed_text(page["raw_text"], suggestions), clean)
        core.set_decision(project, corrections[0]["id"], "accepted")
        core.set_decision(project, removals[0]["id"], "rejected")
        with core.connect(project) as db:
            suggestions = db.execute("SELECT * FROM suggestions ORDER BY start, id").fetchall()
        self.assertEqual(core.reviewed_text(page["raw_text"], suggestions), "quik HEADER\n\nthe quick fox")
        self.assertEqual(page["raw_response"], "original model output")

    def test_invalid_removal_range_fails_page(self):
        project = self.project()
        manager = types.SimpleNamespace(recognize=lambda *args: core.OcrResult(
            "text", "raw", ((0, 5),)
        ))
        core.process_page(project, 1, Checker(), manager)
        with core.connect(project) as db:
            page = db.execute("SELECT status, error, raw_response FROM pages WHERE number = 1").fetchone()
        self.assertEqual(page["status"], "failed")
        self.assertIn("Invalid automatically removed text range", page["error"])
        self.assertEqual(page["raw_response"], "raw")

    def test_confident_page_join_is_automatic_reversible_and_persistent(self):
        project = self.project()
        results = iter([core.OcrResult("The promulga-", "raw 1"),
                        core.OcrResult("tion continued.", "raw 2")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        checker = SpellChecker()
        core.process_page(project, 1, checker, manager)
        with self.assertRaisesRegex(ValueError, "Complete all"):
            core.preview_book(project)
        core.process_page(project, 2, checker, manager)
        text, warnings = core.preview_book(project)
        self.assertEqual(text, "The promulgation continued.")
        self.assertEqual(warnings, [])
        with core.connect(project) as db:
            pages = db.execute("SELECT raw_text, raw_response FROM pages ORDER BY number").fetchall()
            join = db.execute("SELECT * FROM page_joins").fetchone()
        self.assertEqual([page["raw_text"] for page in pages],
                         ["The promulga-", "tion continued."])
        self.assertEqual(join["status"], "accepted")
        core.set_join_decision(project, 1, "rejected")
        self.assertEqual(core.preview_book(project)[0], "The promulga-\n\ntion continued.")
        core.set_join_decision(project, 1, "pending")
        self.assertEqual(core.preview_book(project)[0], "The promulgation continued.")

    def test_capitalized_and_short_page_fragments_require_review(self):
        class AlwaysJoin:
            def unknown(self, words):
                return set(words[:2]) if len(words) == 3 else set()

            def correction(self, word):
                return None

        for first, second in (("Dur", "ing"), ("foo", "BAR"), ("a", "gain"), ("A", "B")):
            with self.subTest(first=first, second=second):
                project = self.project()
                results = iter([core.OcrResult(f"Before {first}-", "one"),
                                core.OcrResult(f"{second} after.", "two")])
                manager = types.SimpleNamespace(recognize=lambda *args: next(results))
                for number in (1, 2):
                    core.process_page(project, number, AlwaysJoin(), manager)
                with core.connect(project) as db:
                    join = db.execute("SELECT * FROM page_joins WHERE left_page = 1").fetchone()
                    self.assertIsNotNone(join)
                    self.assertEqual((join["left_fragment"], join["right_fragment"], join["status"]),
                                     (first, second, "pending"))
                text, warnings = core.preview_book(project)
                self.assertEqual(text, f"Before {first}-\n\n{second} after.")
                self.assertIn("word join needs review", warnings[0])
                core.set_join_decision(project, 1, "accepted")
                self.assertEqual(core.preview_book(project)[0], f"Before {first}{second} after.")
                core.set_join_decision(project, 1, "pending")
                self.assertEqual(core.preview_book(project)[0], text)

    def test_retry_creates_join_after_the_later_page_completed(self):
        project = self.project()
        checker = SpellChecker()
        bad = types.SimpleNamespace(recognize=lambda *args: (_ for _ in ()).throw(RuntimeError("OCR failed")))
        core.process_page(project, 1, checker, bad)
        core.process_page(project, 2, checker, types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("tion continued.", "two")
        ))
        with self.assertRaisesRegex(ValueError, "Complete all"):
            core.preview_book(project)
        core.process_page(project, 1, checker, types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("The promulga-", "one")
        ))
        self.assertEqual(core.preview_book(project), ("The promulgation continued.", []))

    def test_ambiguous_hyphen_requires_review(self):
        project = self.project()
        results = iter([core.OcrResult("It was well-", "one"),
                        core.OcrResult("known to all.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        checker = SpellChecker()
        core.process_page(project, 1, checker, manager)
        core.process_page(project, 2, checker, manager)
        text, warnings = core.preview_book(project)
        self.assertEqual(text, "It was well-\n\nknown to all.")
        self.assertEqual(len(warnings), 1)
        core.set_join_decision(project, 1, "accepted")
        self.assertEqual(core.preview_book(project), ("It was wellknown to all.", []))
        core.set_join_decision(project, 1, "pending")
        self.assertEqual(len(core.preview_book(project)[1]), 1)
        core.set_join_decision(project, 1, "rejected")
        self.assertEqual(core.preview_book(project), ("It was well-\n\nknown to all.", []))

    def test_changed_boundary_is_not_joined_and_is_reported(self):
        project = self.project()
        results = iter([core.OcrResult("It was quik-", "one"),
                        core.OcrResult("ly done.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        checker = Checker()
        core.process_page(project, 1, checker, manager)
        core.process_page(project, 2, checker, manager)
        core.set_join_decision(project, 1, "accepted")
        with core.connect(project) as db:
            suggestion = db.execute("SELECT id FROM suggestions WHERE page_number = 1").fetchone()
        core.set_decision(project, suggestion["id"], "accepted")
        text, warnings = core.preview_book(project)
        self.assertEqual(text, "It was quick-\n\nly done.")
        self.assertIn("boundary changed", warnings[0])
        with self.assertRaisesRegex(ValueError, "text changed"):
            core.set_join_decision(project, 1, "accepted")

    def test_page_boundary_does_not_cross_heading_or_format_markers(self):
        self.assertIsNone(core.boundary_fragments("a break-", "# Chapter"))
        self.assertIsNone(core.boundary_fragments("a break-", "*italic*"))
        self.assertIsNone(core.boundary_fragments("a break—", "through"))
        self.assertIsNone(core.boundary_fragments("an éBreak-", "through"))
        self.assertIsNone(core.boundary_fragments("a break-", "e\u0301cole"))

    def test_unhandled_formatted_boundary_is_reported(self):
        project = self.project()
        results = iter([core.OcrResult("An *inter-*", "one"),
                        core.OcrResult("*rupted* passage.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        checker = SpellChecker()
        core.process_page(project, 1, checker, manager)
        core.process_page(project, 2, checker, manager)
        text, warnings = core.preview_book(project)
        self.assertEqual(text, "An *inter-*\n\n*rupted* passage.")
        self.assertIn("not automatically checked", warnings[0])

    def test_existing_project_without_joins_table_is_upgraded(self):
        project = self.project()
        with core.connect(project) as db:
            db.execute("DROP TABLE page_joins")
        results = iter([core.OcrResult("The promulga-", "one"),
                        core.OcrResult("tion continued.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        checker = SpellChecker()
        core.process_page(project, 1, checker, manager)
        core.process_page(project, 2, checker, manager)
        self.assertEqual(core.preview_book(project)[0], "The promulgation continued.")

    def test_preview_does_not_silently_skip_missing_page(self):
        project = self.project()
        with core.connect(project) as db:
            db.execute("UPDATE pages SET status = 'complete', raw_text = 'first' WHERE number = 1")
            db.execute("DELETE FROM pages WHERE number = 2")
            db.execute("INSERT INTO pages (number, entry, status, raw_text) VALUES (3, 'p3', 'complete', 'third')")
        with self.assertRaisesRegex(ValueError, "missing page"):
            core.preview_book(project)

    def test_marker_layout_candidates_are_ordered_and_ambiguous_matches_unplaced(self):
        from marker.renderers.json import JSONBlockOutput, JSONOutput
        from marker.renderers.markdown import MarkdownRenderer

        def block(number, html):
            return JSONBlockOutput(
                id=f"/page/0/SectionHeader/{number}", block_type="SectionHeader",
                html=html, polygon=[], bbox=[0, number, 10, number + 1],
            )

        layout = JSONOutput(children=[
            block(1, "<h1>1</h1>"), block(2, "<h2>Notes</h2>"),
            block(3, "<h1>1</h1>"),
        ], metadata={})
        text = "# 1\n\n## Notes\n\n# 1"
        convert = MarkdownRenderer().md_cls.convert
        candidates = layout_chapters(layout, text, convert)
        self.assertEqual([item.raw_offset for item in candidates], [0, 5, 15])
        self.assertEqual([item.automatic for item in candidates], [True, False, True])
        self.assertEqual([item.block_id for item in candidates],
                         ["/page/0/SectionHeader/1", "/page/0/SectionHeader/2",
                          "/page/0/SectionHeader/3"])
        ambiguous = layout_chapters(layout, text + "\n\n# 1", convert)
        self.assertEqual([item.raw_offset for item in ambiguous], [None, 5, None])
        self.assertFalse(ambiguous[0].automatic)

    def test_chapter_storage_migrates_existing_project_and_keeps_layout(self):
        project = self.project()
        with core.connect(project) as db:
            db.execute("DROP TABLE chapters")
            db.execute("DROP TABLE page_layout")
        result = core.OcrResult(
            "# 1\n\nText\n\n## Notes", "raw", layout='{"layout": true}',
            chapters=(core.ChapterCandidate("1", 0, "heading-1", True),
                      core.ChapterCandidate("Notes", 11, "heading-2")),
        )
        core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
        with core.connect(project) as db:
            chapters = db.execute("SELECT * FROM chapters ORDER BY raw_offset").fetchall()
            stored = db.execute("SELECT layout_json FROM page_layout WHERE page_number = 1").fetchone()
            self.assertEqual(stored[0], result.layout)
            self.assertEqual([(c["title"], c["status"], c["block_id"]) for c in chapters],
                             [("1", "accepted", "heading-1"), ("Notes", "pending", "heading-2")])
        core.set_chapter_decision(project, chapters[1]["id"], "accepted")
        core.set_chapter_decision(project, chapters[0]["id"], "rejected")
        with core.connect(project) as db:
            self.assertEqual([row["status"] for row in db.execute("SELECT * FROM chapters ORDER BY raw_offset")],
                             ["rejected", "accepted"])

    def test_manual_chapter_tracks_corrections_and_removed_header(self):
        project = self.project()
        raw = "HEADER\n\nthe quik fox\n\nSecond"
        result = core.OcrResult(raw, "raw", ((0, 8),))
        core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
        core.process_page(project, 2, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("last", "raw")))
        with core.connect(project) as db:
            spelling = db.execute("SELECT id FROM suggestions WHERE replacement != ''").fetchone()[0]
            removal = db.execute("SELECT id FROM suggestions WHERE replacement = ''").fetchone()[0]
        core.set_decision(project, spelling, "accepted")
        with self.assertRaisesRegex(ValueError, "corrected word"):
            core.add_chapter(project, 1, len("the qu"), "bad position")
        chapter_id = core.add_chapter(project, 1, len("the quick fox\n\n"), "Second")
        text, warnings = core.preview_book(project)
        self.assertIn("the quick fox\n\n# Second", text)
        self.assertEqual(warnings, [])
        core.set_decision(project, spelling, "rejected")
        core.set_decision(project, removal, "rejected")
        with core.connect(project) as db:
            chapter = db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            self.assertEqual(chapter["raw_offset"], raw.index("Second"))
            self.assertEqual(core.chapter_position(db, chapter), raw.index("Second"))
        self.assertIn("# Second", core.preview_book(project)[0])
        core.remove_chapter(project, chapter_id)
        self.assertNotIn("# Second", core.preview_book(project)[0])

    def test_rename_chapter_preserves_position_and_decision(self):
        project = self.project()
        core.process_page(project, 1, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("First\n\nChapter", "raw")))
        chapter_id = core.add_chapter(project, 1, 7, "Old")
        core.set_chapter_decision(project, chapter_id, "rejected")
        with core.connect(project) as db:
            before = dict(db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone())
        core.rename_chapter(project, chapter_id, "  New label  ")
        with core.connect(project) as db:
            after = dict(db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone())
        self.assertEqual(after, {**before, "title": "New label"})
        with self.assertRaisesRegex(ValueError, "chapter label"):
            core.rename_chapter(project, chapter_id, "  ")
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            core.rename_chapter(project, chapter_id + 100, "Missing")
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT title FROM chapters WHERE id = ?", (chapter_id,)).fetchone()[0],
                             "New label")

    def test_chapter_break_blocks_existing_join_without_changing_decision(self):
        project = self.project()
        results = iter([core.OcrResult("The promulga-", "one"),
                        core.OcrResult("tion continued.", "two")])
        manager = types.SimpleNamespace(recognize=lambda *args: next(results))
        for number in (1, 2):
            core.process_page(project, number, SpellChecker(), manager)
        chapter_id = core.add_chapter(project, 2, 0, "Manual")
        text, warnings = core.preview_book(project)
        self.assertIn("promulga-", text)
        self.assertIn("chapter boundary", warnings[0])
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT status FROM page_joins").fetchone()[0], "accepted")
        core.set_chapter_decision(project, chapter_id, "rejected")
        self.assertEqual(core.preview_book(project), ("The promulgation continued.", []))
        core.set_chapter_decision(project, chapter_id, "accepted")
        self.assertIn("chapter boundary", core.preview_book(project)[1][0])

    def test_unplaced_and_hidden_candidates_require_attention(self):
        project = self.project()
        result = core.OcrResult(
            "# 1\n\nText", "raw", ((0, 5),), '{"layout":true}',
            (core.ChapterCandidate("1", 0, "hidden", True),
             core.ChapterCandidate("Other", None, "unplaced")),
        )
        core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
        core.process_page(project, 2, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("end", "raw")))
        with core.connect(project) as db:
            chapters = db.execute("SELECT * FROM chapters ORDER BY id").fetchall()
        self.assertEqual([item["status"] for item in chapters], ["pending", "pending"])
        for chapter in chapters:
            with self.assertRaisesRegex(ValueError, "visible text position"):
                core.set_chapter_decision(project, chapter["id"], "accepted")
        self.assertEqual(len(core.preview_book(project)[1]), 2)
        core.add_chapter(project, 1, 0, "Placed", chapters[1]["id"])
        core.set_chapter_decision(project, chapters[1]["id"], "accepted")
        self.assertIn("# Placed", core.preview_book(project)[0])

    def test_confirmed_chapter_becomes_stale_if_its_text_is_removed(self):
        project = self.project()
        result = core.OcrResult(
            "# 1\n\nText", "raw", ((0, 5),), '{"layout":true}',
            (core.ChapterCandidate("1", 0, "heading", True),),
        )
        core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
        core.process_page(project, 2, Checker(), types.SimpleNamespace(
            recognize=lambda *args: core.OcrResult("end", "raw")))
        with core.connect(project) as db:
            chapter_id = db.execute("SELECT id FROM chapters").fetchone()[0]
            removal_id = db.execute("SELECT id FROM suggestions").fetchone()[0]
        core.set_decision(project, removal_id, "rejected")
        core.set_chapter_decision(project, chapter_id, "accepted")
        self.assertIn("# 1", core.preview_book(project)[0])
        core.set_decision(project, removal_id, "accepted")
        text, warnings = core.preview_book(project)
        self.assertNotIn("# 1", text)
        self.assertIn("chapter position needs to be placed or restored", warnings[0])
        core.set_decision(project, removal_id, "rejected")
        self.assertIn("# 1", core.preview_book(project)[0])

    def test_invalid_layout_candidate_fails_before_page_is_committed(self):
        project = self.project()
        result = core.OcrResult("text", "raw", layout="{}",
                                chapters=(core.ChapterCandidate("bad", 10, "block"),))
        core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
        with core.connect(project) as db:
            page = db.execute("SELECT status, error FROM pages WHERE number = 1").fetchone()
            self.assertEqual(page["status"], "failed")
            self.assertIn("Invalid Marker chapter candidate", page["error"])
            self.assertEqual(db.execute("SELECT count(*) FROM chapters").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM page_layout").fetchone()[0], 0)

    def test_existing_completed_project_allows_manual_chapters_without_backfill(self):
        project = self.project()
        with core.connect(project) as db:
            db.execute("UPDATE pages SET status = 'complete', raw_text = 'old text' ")
            db.execute("DROP TABLE chapters")
            db.execute("DROP TABLE page_layout")
        chapter_id = core.add_chapter(project, 1, 0, "Opening")
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM page_layout").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT origin FROM chapters WHERE id = ?", (chapter_id,)).fetchone()[0],
                             "manual")
        self.assertIn("# Opening", core.preview_book(project)[0])


if __name__ == "__main__":
    unittest.main()
