import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from PIL import Image

import core
from book_document import Review, load_document, replace_text, save_document
from publication_metadata import PublicationMetadata, load_metadata, read_cover, save_metadata
from whole_book_ui import BookMetadataDialog, WholeBookWindow, _changed_span


class ChangedSpanTests(unittest.TestCase):
    def test_insert_delete_and_replace_across_chunk_boundary(self):
        original = "a" * 4095 + "😀" + "b" * 4100
        for start, end, replacement in ((4095, 4095, "XY"), (4095, 4097, ""), (4096, 4098, "🦊")):
            changed = original[:start] + replacement + original[end:]
            first, old_end, new_end = _changed_span(original, changed)
            self.assertEqual(original[:first] + changed[first:new_end] + original[old_end:], changed)
            self.assertEqual((first, old_end, new_end), (start, end, start + len(replacement)))


class WholeBookWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-whole-book-ui-")
        self.addCleanup(self.temporary.cleanup)
        patcher = patch.object(core, "WORKSPACES", Path(self.temporary.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        self.project = core.create_project(fixture, core.inspect_source(fixture), 1, 2, whole_book=True)

    def complete(self, first="A wrng sentence.", second="Another page."):
        with core.connect(self.project) as db:
            db.execute("UPDATE pages SET status='complete', raw_text=?, raw_response='one' WHERE number=1", (first,))
            db.execute("UPDATE pages SET status='complete', raw_text=?, raw_response='two' WHERE number=2", (second,))
            if "wrng" in first:
                start = first.index("wrng")
                db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                           "VALUES (1, ?, ?, 'wrng', 'wrong')", (start, start + 4))

    def position(self, window, start, end=None):
        projection = window.projection
        cursor = window.editor.textCursor()
        cursor.setPosition(projection.qt[projection.to_display[start]])
        if end is not None:
            cursor.setPosition(projection.qt[projection.to_display[end]], QTextCursor.MoveMode.KeepAnchor)
        window.editor.setTextCursor(cursor)

    def test_metadata_and_cover_can_be_saved_before_ocr_and_reopened(self):
        image_path = Path(self.temporary.name) / "cover.png"
        Image.new("RGB", (40, 60), "red").save(image_path)
        original_image = image_path.read_bytes()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertTrue(window.metadata_button.isEnabled())
        errors = []

        def enter_details():
            dialog = self.application.activeModalWidget()
            try:
                self.assertIsInstance(dialog, BookMetadataDialog)
                dialog.title_input.setText("The Test Book")
                dialog.authors_input.setPlainText("First Author\nSecond Author")
                dialog.language_input.setText("en-US")
                dialog.publisher_input.setText("Example Press")
                dialog.date_input.setText("1950")
                dialog.description_input.setPlainText("A description.")
                dialog.rights_input.setPlainText("Public domain")
                dialog.identifier_input.setText("ISBN-123")
                dialog.subjects_input.setPlainText("Adventure\nScience fiction")
                dialog.choose_cover_button.click()
                self.assertFalse(dialog.cover_preview.pixmap().isNull())
            except Exception as exc:
                errors.append(exc)
            finally:
                dialog.accept()

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(image_path), "")), \
                patch.object(QMessageBox, "critical") as error:
            QTimer.singleShot(0, enter_details)
            window.metadata_button.click()
        self.assertFalse(errors)
        error.assert_not_called()
        with core.connect(self.project) as db:
            metadata, revision = load_metadata(db)
            self.assertEqual(revision, 1)
            self.assertEqual(metadata.title, "The Test Book")
            self.assertEqual(metadata.authors, ("First Author", "Second Author"))
            self.assertEqual(metadata.subjects, ("Adventure", "Science fiction"))
            self.assertEqual(metadata.language, "en-US")
            self.assertEqual(metadata.publisher, "Example Press")
            self.assertEqual(metadata.publication_date, "1950")
            self.assertEqual(metadata.description, "A description.")
            self.assertEqual(metadata.rights, "Public domain")
            self.assertEqual(metadata.identifier, "ISBN-123")
            self.assertEqual(metadata.cover.data, original_image)
            self.assertIsNone(db.execute(
                "SELECT name FROM sqlite_master WHERE name='book_document'").fetchone())
        image_path.unlink()
        window.close()
        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)

        def remove_cover(cancel):
            dialog = self.application.activeModalWidget()
            try:
                self.assertEqual(dialog.title_input.text(), "The Test Book")
                self.assertEqual(dialog.cover.name, "cover.png")
                self.assertFalse(dialog.cover_preview.pixmap().isNull())
                dialog.clear_cover_button.click()
            except Exception as exc:
                errors.append(exc)
            finally:
                dialog.reject() if cancel else dialog.accept()

        QTimer.singleShot(0, lambda: remove_cover(True))
        reopened.metadata_button.click()
        with core.connect(self.project) as db:
            self.assertEqual(load_metadata(db), (metadata, 1))
        QTimer.singleShot(0, lambda: remove_cover(False))
        reopened.metadata_button.click()
        with core.connect(self.project) as db:
            saved, revision = load_metadata(db)
            self.assertEqual(saved, replace(metadata, cover=None))
            self.assertEqual(revision, 2)
        self.assertFalse(errors)

    def test_metadata_conflict_keeps_dialog_changes_available(self):
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        errors, retained = [], []

        def save_conflicting_change():
            dialog = self.application.activeModalWidget()
            dialog.title_input.setText("My unsaved title")
            with core.connect(self.project) as db:
                db.execute("BEGIN IMMEDIATE")
                save_metadata(db, 0, PublicationMetadata(title="Another window"))
            dialog.accept()

        def report_error(title, message):
            errors.append(str(message))

            def cancel_after_inspection():
                dialog = self.application.activeModalWidget()
                retained.append(dialog.title_input.text())
                dialog.reject()

            QTimer.singleShot(0, cancel_after_inspection)

        with patch.object(window, "error", side_effect=report_error):
            QTimer.singleShot(0, save_conflicting_change)
            window.metadata_button.click()
        self.assertTrue(any("changed in another window" in error for error in errors))
        self.assertEqual(retained, ["My unsaved title"])
        with core.connect(self.project) as db:
            self.assertEqual(load_metadata(db), (PublicationMetadata(title="Another window"), 1))

    def test_invalid_cover_selection_keeps_existing_cover(self):
        source = Path(self.temporary.name) / "cover.png"
        Image.new("RGB", (20, 30), "red").save(source)
        cover = read_cover(source)
        invalid = Path(self.temporary.name) / "bad.png"
        invalid.write_bytes(b"not an image")
        dialog = BookMetadataDialog(PublicationMetadata(cover=cover))
        self.addCleanup(dialog.close)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(invalid), "")), \
                patch.object(QMessageBox, "critical") as error:
            dialog.choose_cover_button.click()
        error.assert_called_once()
        self.assertEqual(dialog.values().cover, cover)
        self.assertFalse(dialog.cover_preview.pixmap().isNull())

    def test_metadata_save_does_not_change_document_undo_history(self):
        self.complete(first="First page.", second="Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book.text
        self.position(window, len(original))
        window.editor.insertPlainText(" Edit")

        def save_title():
            dialog = self.application.activeModalWidget()
            dialog.title_input.setText("A book")
            dialog.accept()

        QTimer.singleShot(0, save_title)
        window.metadata_button.click()
        window.history(True)
        self.assertEqual(window.book.text, original)
        with core.connect(self.project) as db:
            self.assertEqual(load_metadata(db), (PublicationMetadata(title="A book"), 1))

    def test_export_uses_saved_document_and_warns_about_pending_issues(self):
        class ImmediateTask:
            def __init__(self, task, *args):
                self.task = task

            def run_task(self):
                return self.task()

        self.complete()
        window = WholeBookWindow(file_task_dialog_class=ImmediateTask)
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, len(window.book.text))
        QTest.keyClicks(window.editor, " Edited.")
        expected = window.book
        destination = Path(self.temporary.name) / "edited.md"
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No), \
                patch.object(QFileDialog, "getSaveFileName") as dialog:
            window.export_book("md")
            dialog.assert_not_called()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", return_value=(str(destination), "")), \
                patch.object(window, "error") as error:
            window.export_button.menu().actions()[0].trigger()
        error.assert_not_called()
        self.assertIn("Edited\\.", destination.read_text(encoding="utf-8"))
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], expected)
            self.assertNotIn("Edited.", db.execute(
                "SELECT raw_text FROM pages WHERE number = 2").fetchone()[0])

    def test_export_rejects_document_changed_during_file_dialog(self):
        self.complete(first="First page.", second="Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        destination = Path(self.temporary.name) / "changed.md"

        def choose_file(*args):
            with core.connect(self.project) as db:
                db.execute("BEGIN IMMEDIATE")
                book, revision = load_document(db)
                save_document(db, revision, replace_text(book, 0, 0, "Other edit. "))
            return str(destination), ""

        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", side_effect=choose_file), \
                patch.object(window, "error") as error:
            window.export_book("md")
        self.assertFalse(destination.exists())
        self.assertIn("changed during export", str(error.call_args))

    def test_export_warns_when_markdown_requires_html_and_blocks_protected_text(self):
        self.complete(first="A *styled* passage.", second="The end.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as warning, \
                patch.object(QFileDialog, "getSaveFileName") as dialog:
            window.export_book("md")
        self.assertIn("readers that disable HTML", str(warning.call_args))
        dialog.assert_not_called()
        first = replace(window.book.blocks[0], protected=True)
        window.book = replace(window.book, blocks=(first, *window.book.blocks[1:]))
        with patch.object(window, "error") as error, patch.object(QFileDialog, "getSaveFileName") as dialog:
            window.export_book("docx")
        self.assertIn("protected OCR markup", str(error.call_args))
        dialog.assert_not_called()

    def test_epub_export_uses_stable_generated_or_user_identifier(self):
        class ImmediateTask:
            def __init__(self, task, *args):
                self.task = task

            def run_task(self):
                return self.task()

        self.complete(first="First page.", second="Second page.")
        initial = PublicationMetadata(title="My Book", authors=("An Author",), language="en")
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            save_metadata(db, 0, replace(initial, identifier="isbn:978-1-2345"))
        window = WholeBookWindow(file_task_dialog_class=ImmediateTask)
        self.addCleanup(window.close)
        window.load_project(self.project)

        def export(current_window, filename):
            destination = Path(self.temporary.name) / filename
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                    patch.object(QFileDialog, "getSaveFileName", return_value=(str(destination), "")), \
                    patch.object(current_window, "error") as error:
                current_window.export_button.menu().actions()[3].trigger()
            error.assert_not_called()
            with zipfile.ZipFile(destination) as archive:
                root = ET.fromstring(archive.read("EPUB/package.opf"))
                identifier = root.find("{http://www.idpf.org/2007/opf}metadata/"
                                       "{http://purl.org/dc/elements/1.1/}identifier").text
            return identifier

        self.assertEqual(export(window, "explicit.epub"), "isbn:978-1-2345")
        with core.connect(self.project) as db:
            self.assertIsNone(db.execute(
                "SELECT value FROM metadata WHERE key='epub_generated_identifier'").fetchone())
            db.execute("BEGIN IMMEDIATE")
            save_metadata(db, 1, initial)
        generated = export(window, "first.epub")
        self.assertRegex(generated, r"^urn:uuid:[0-9a-f-]{36}$")
        window.close()
        reopened = WholeBookWindow(file_task_dialog_class=ImmediateTask)
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        self.assertEqual(export(reopened, "second.epub"), generated)
        with core.connect(self.project) as db:
            metadata, revision = load_metadata(db)
            self.assertEqual(metadata, initial)
            db.execute("BEGIN IMMEDIATE")
            save_metadata(db, revision, replace(metadata, identifier="isbn:978-1-2345"))
        self.assertEqual(export(reopened, "third.epub"), "isbn:978-1-2345")

    def test_epub_cancel_missing_metadata_and_metadata_conflict_do_not_create_identifier(self):
        self.complete(first="First page.", second="Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        with patch.object(window, "error") as error, patch.object(QFileDialog, "getSaveFileName") as dialog:
            window.export_book("epub")
        self.assertIn("book title", str(error.call_args))
        dialog.assert_not_called()
        metadata = PublicationMetadata(title="Test", language="en")
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            save_metadata(db, 0, metadata)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            window.export_book("epub")
        destination = Path(self.temporary.name) / "changed.epub"

        def choose_file(*args):
            with core.connect(self.project) as db:
                db.execute("BEGIN IMMEDIATE")
                save_metadata(db, 1, replace(metadata, title="Changed elsewhere"))
            return str(destination), ""

        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", side_effect=choose_file), \
                patch.object(window, "error") as error:
            window.export_book("epub")
        self.assertIn("metadata changed during export", str(error.call_args))
        self.assertFalse(destination.exists())
        with core.connect(self.project) as db:
            self.assertIsNone(db.execute(
                "SELECT value FROM metadata WHERE key='epub_generated_identifier'").fetchone())

    def test_imported_visual_heading_is_formatted_without_outline_entry(self):
        self.complete(first="### *Temple*", second="The body.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertTrue(window.book.text.startswith("Temple"))
        self.position(window, 0, 1)
        self.assertEqual(window.editor.textCursor().blockFormat().headingLevel(), 3)
        heading_format = window.editor.textCursor().charFormat()
        self.assertGreaterEqual(heading_format.fontWeight(), 700)
        self.assertGreater(heading_format.fontPointSize(), window.editor.font().pointSizeF())
        self.assertTrue(heading_format.fontItalic())
        self.assertEqual(window.outline.count(), 0)
        self.assertFalse(window.book.runs[0].bold)
        window.normal_button.click()
        self.position(window, 0, 1)
        self.assertLess(window.editor.textCursor().charFormat().fontWeight(), 700)
        self.assertTrue(window.editor.textCursor().charFormat().fontItalic())
        self.assertEqual(window.book.blocks[0].kind, "paragraph")

    def test_typing_after_heading_starts_a_normal_paragraph(self):
        self.complete(first="### Temple", second="The body.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, len("Temple"))
        QTest.keyClick(window.editor, Qt.Key.Key_Return)
        QTest.keyClicks(window.editor, "New text")
        self.application.processEvents()
        offset = window.book.text.index("New text")
        block = next(b for b in window.book.blocks if b.start <= offset < b.end)
        self.assertEqual(block.kind, "paragraph")
        self.assertFalse(window.style_at(offset + 1)[0])
        self.position(window, offset, offset + 1)
        self.assertLess(window.editor.textCursor().charFormat().fontWeight(), 700)

    def test_rerender_preserves_layout_of_unformatted_paragraphs(self):
        paragraph = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 3
        self.complete("*Opening* " + "\n\n".join([paragraph] * 220), "Ending with *italic* text.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.resize(1200, 900)
        window.load_project(self.project)
        window.show()
        self.application.processEvents()
        self.position(window, 50, 70)
        window.render()
        self.application.processEvents()

        document = window.editor.document()
        layout = document.documentLayout()
        layout.documentSize()
        position = window.projection.qt[window.projection.to_display[len(window.book.text) // 2]]
        block = document.findBlock(position)
        self.assertTrue(block.text())
        self.assertGreater(layout.blockBoundingRect(block).height(), 0)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

    def test_ocr_gating_and_persistent_text_review_undo(self):
        window = WholeBookWindow()
        window.load_project(self.project)
        self.assertTrue(window.editor.isReadOnly())
        self.assertIsNone(window.book)
        self.complete()
        window.initialize()
        self.assertFalse(window.editor.isReadOnly())
        self.assertEqual(window.book.text, "A wrng sentence.\n\nAnother page.")
        window.issues.setCurrentRow(0)
        window.decide("accepted")
        self.assertEqual(window.book.text, "A wrong sentence.\n\nAnother page.")
        self.position(window, len(window.book.text))
        QTest.keyClicks(window.editor, "!")
        self.assertTrue(window.book.text.endswith("!"))
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        self.assertFalse(window.book.text.endswith("!"))
        window.history(True)
        self.assertIn("wrng", window.book.text)
        window.history(False)
        self.assertIn("wrong", window.book.text)
        window.close()
        reopened = WholeBookWindow()
        reopened.load_project(self.project)
        self.assertIn("wrong", reopened.book.text)
        reopened.history(True)
        self.assertIn("wrng", reopened.book.text)
        reopened.close()

    def test_reject_numbered_removal_persists_and_can_be_undone(self):
        self.complete("2.\n\nBody text.", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                       "VALUES (1, 0, 4, '2.' || char(10) || char(10), '', 'accepted')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        issue = next(index for index in range(window.issues.count())
                     if window.issues.item(index).text().startswith("[accepted] removal:"))
        window.issues.setCurrentRow(issue)
        with patch.object(window, "error") as error:
            window.reject.click()
        error.assert_not_called()
        self.assertTrue(window.book.text.startswith("2.\n\nBody text."))
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        self.assertEqual(window.book, original)
        window.history(False)
        self.assertTrue(window.book.text.startswith("2.\n\nBody text."))

    def test_unicode_formatting_structure_and_independent_scan_navigation(self):
        self.complete("First 😀 page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        start = window.book.text.index("😀")
        self.position(window, start, start + 1)
        window.toggle_style("italic")
        self.assertTrue(any(run.text == "😀" and run.italic for run in window.book.runs))
        self.position(window, 0)
        window.change_kind("chapter")
        self.assertEqual(window.book.blocks[0].kind, "chapter")
        window.following = True
        window.cursor_changed()
        before = window.editor.textCursor().position()
        window.browse(1)
        self.assertFalse(window.following)
        self.assertEqual(window.scan_number, 2)
        self.assertEqual(window.editor.textCursor().position(), before)
        window.follow_text()
        self.assertTrue(window.following)
        self.assertEqual(window.scan_number, 1)
        self.position(window, len(window.book.text) - 1)
        QTest.keyClicks(window.editor, "XYZ")
        self.position(window, len(window.book.text) - 2)
        window.follow_text()
        self.assertEqual(window.scan_number, 2)
        self.assertIn("approximate marker", window.scan_label.text())
        window.close()

    def test_single_click_outline_jumps_to_heading(self):
        self.complete("First chapter.\n\nOpening text.", "Later section.\n\nEnding text.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        section = window.book.text.index("Later section.")
        self.position(window, section)
        window.change_kind("section")
        window.show()
        self.application.processEvents()
        self.position(window, 0)
        item = window.outline.item(1)
        QTest.mouseClick(window.outline.viewport(), Qt.MouseButton.LeftButton,
                         pos=window.outline.visualItemRect(item).center())
        self.assertEqual(window.selection(), (section, section))
        self.assertTrue(window.editor.viewport().rect().intersects(window.editor.cursorRect()))
        self.position(window, 0)
        QTest.mouseClick(window.outline.viewport(), Qt.MouseButton.LeftButton,
                         pos=window.outline.visualItemRect(item).center())
        self.assertEqual(window.selection(), (section, section))
        window.outline.setCurrentRow(0)
        QTest.keyClick(window.outline, Qt.Key.Key_Return)
        self.assertEqual(window.selection(), (0, 0))

    def test_protected_markup_and_conflicts_keep_unsaved_buffer(self):
        self.complete("A `code` sample.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        self.assertTrue(window.book.blocks[0].protected)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        self.assertTrue(window.unsaved)
        self.assertTrue(window.editor.toPlainText().startswith("X"))
        self.assertFalse(window.book.text.startswith("X"))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()
        self.assertFalse(window.unsaved)
        self.assertFalse(window.editor.toPlainText().startswith("X"))
        window.close()

    def test_keep_literal_requires_no_confirmation_and_remains_undoable(self):
        self.complete("A `code` sample.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        original = window.book
        issue = next(index for index in range(window.issues.count())
                     if "unsupported:" in window.issues.item(index).text())
        window.issues.setCurrentRow(issue)
        self.assertTrue(window.literal.isEnabled())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as confirmation:
            window.literal.click()
        confirmation.assert_not_called()
        self.assertFalse(window.book.blocks[0].protected)
        self.assertEqual(window.book.text, original.text)
        window.history(True)
        self.assertEqual(window.book, original)
        window.close()
        reopened = WholeBookWindow()
        reopened.load_project(self.project)
        reopened.history(False)
        self.assertFalse(reopened.book.blocks[0].protected)
        reopened.close()

    def test_unsupported_issues_show_flagged_text_and_reason(self):
        self.complete("# [First heading](https://example.test/a)\n\n"
                      "# [Second heading](https://example.test/b)", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        issues = [window.issues.item(index) for index in range(window.issues.count())
                  if "unsupported:" in window.issues.item(index).text()]
        self.assertEqual(len(issues), 2)
        self.assertIn("First heading", issues[0].text())
        self.assertIn("Second heading", issues[1].text())
        self.assertIn("[Page 1]", issues[0].text())
        self.assertIn("Unsupported Markdown element: link_open.", issues[0].text())
        self.assertIn("# [First heading](https://example.test/a)", issues[0].toolTip())
        window.next_issue.click()
        self.assertIn("First heading", window.editor.textCursor().selectedText())
        window.close()

    def test_long_unsupported_preview_has_safe_longer_tooltip(self):
        self.complete("# <span>" + "x" * 150 + "</span>", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        item = next(window.issues.item(index) for index in range(window.issues.count())
                    if "unsupported:" in window.issues.item(index).text())
        self.assertIn("...", item.text())
        self.assertIn("&lt;span&gt;", item.toolTip())
        self.assertIn("x" * 150, item.toolTip())
        window.close()

    def test_issues_follow_book_position_with_unmapped_at_end(self):
        self.complete("First alpha rain-", "bow bravo.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        join = next(review for review in window.book.reviews if review.kind == "join")
        boundary = next(review for review in window.book.reviews if review.kind == "boundary")
        alpha = window.book.text.index("alpha")
        bravo = window.book.text.index("bravo")
        reviews = (
            Review("late", "spelling", "pending", "bravo", "BRAVO", (), bravo, bravo + 5),
            Review("unknown", "spelling", "pending", "missing", "MISSING", (), None, None),
            boundary,
            join,
            Review("early", "spelling", "pending", "alpha", "ALPHA", (), alpha, alpha + 5),
        )
        window.book = replace(window.book, reviews=reviews)
        window.refresh_book_lists()
        identifiers = [window.issues.item(i).data(Qt.ItemDataRole.UserRole)
                       for i in range(window.issues.count())]
        self.assertEqual(identifiers, ["early", join.id, boundary.id, "late", "unknown"])
        self.assertIn("(unmapped)", window.issues.item(4).text())
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, "early")
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, join.id)
        self.assertEqual(window.editor.textCursor().selectedText().replace("\u2029", "\n"), "rain-\n\nbow")
        window.refresh_book_lists()
        self.assertEqual(window.current_issue().id, join.id)
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, boundary.id)
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, "late")
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, "unknown")
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, "early")

    def test_next_issue_skips_reviewed_and_hidden_items_and_wraps(self):
        raw = "alpha bravo charlie delta echo hidden"
        self.complete(raw, "Second page.")
        with core.connect(self.project) as db:
            for word, status in (("alpha", "accepted"), ("bravo", "pending"), ("charlie", "rejected"),
                                 ("delta", "superseded"), ("echo", "pending"), ("hidden", "pending")):
                start = raw.index(word)
                db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                           "VALUES (1, ?, ?, ?, ?, ?)", (start, start + len(word), word, word.upper(), status))
            db.execute("INSERT INTO project_dictionary (key, word) VALUES ('hidden', 'hidden')")
        window = WholeBookWindow()
        window.load_project(self.project)
        self.assertTrue(window.next_issue.isEnabled())
        window.next_issue.click()
        self.assertEqual(window.current_issue().original, "bravo")
        window.next_issue.click()
        self.assertEqual(window.current_issue().original, "echo")
        window.next_issue.click()
        self.assertEqual(window.current_issue().original, "bravo")
        window.decide("rejected")
        self.assertEqual(window.current_issue().original, "echo")
        self.position(window, 0)
        window.next_issue.click()
        self.assertEqual(window.editor.textCursor().selectedText(), "echo")
        window.decide("rejected")
        self.assertFalse(window.next_issue.isEnabled())
        self.assertGreater(window.issues.count(), 0)
        window.close()

    def test_reject_advances_pending_issues_and_keeps_last_location(self):
        first, second = "First alpha reviewed.", "Second bravo."
        self.complete(first, second)
        with core.connect(self.project) as db:
            for page, text, word, status in ((1, first, "alpha", "pending"),
                                             (1, first, "reviewed", "rejected"),
                                             (2, second, "bravo", "pending")):
                start = text.index(word)
                db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (page, start, start + len(word), word, word.upper(), status))
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        window.next_issue.click()
        self.assertEqual(window.current_issue().original, "bravo")
        window.reject.click()
        self.assertEqual(window.current_issue().original, "alpha")
        self.assertEqual(window.editor.textCursor().selectedText(), "alpha")
        self.assertEqual(window.scan_number, 1)
        window.reject.click()
        self.assertFalse(window.next_issue.isEnabled())
        self.assertEqual(window.editor.textCursor().selectionStart(), first.index("alpha"))
        self.assertEqual(window.editor.textCursor().selectedText(), "alpha")
        with core.connect(self.project) as db:
            saved, _ = load_document(db)
        self.assertTrue(all(review.status == "rejected" for review in saved.reviews))

    def test_custom_correction_prefills_original_ocr_text(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        original = window.book
        with patch("whole_book_ui.QInputDialog.getText", return_value=("wrng", False)) as dialog:
            window.correction.click()
        self.assertEqual(dialog.call_args.kwargs["text"], "wrng")
        self.assertEqual(window.book, original)
        with patch("whole_book_ui.QInputDialog.getText", return_value=("corrected", True)):
            window.correction.click()
        self.assertEqual(window.current_issue().replacement, "corrected")
        self.assertEqual(window.book.text, original.text)
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)

    def test_mark_word_correct_advances_past_hidden_matches_and_keeps_last_location(self):
        first, second = "First wrng.", "Second wrng typo."
        self.complete(first, second)
        with core.connect(self.project) as db:
            for word in ("wrng", "typo"):
                start = second.index(word)
                db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                           "VALUES (2, ?, ?, ?, ?)", (start, start + len(word), word, word + "x"))
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.show()
        self.application.processEvents()
        window.next_issue.click()
        window.next_issue.click()
        self.assertEqual(window.scan_number, 2)
        window.mark_correct.click()
        self.assertEqual(window.current_issue().original, "typo")
        self.assertEqual(window.editor.textCursor().selectedText(), "typo")
        self.assertEqual(window.scan_number, 2)
        self.assertTrue(window.issues.viewport().rect().intersects(
            window.issues.visualItemRect(window.issues.currentItem())))
        position = window.selection()
        window.mark_correct.click()
        self.assertFalse(window.next_issue.isEnabled())
        self.assertEqual(window.selection(), position)
        with core.connect(self.project) as db:
            saved, _ = load_document(db)
        self.assertEqual(saved.dictionary, ("typo", "wrng"))
        self.assertEqual(saved.text, first + "\n\n" + second)

    def test_accept_advances_pending_issues_and_keeps_last_location(self):
        first, second = "First alpha reviewed.", "Second bravo."
        self.complete(first, second)
        with core.connect(self.project) as db:
            for page, text, word in ((1, first, "alpha"), (2, second, "bravo")):
                start = text.index(word)
                db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                           "VALUES (?, ?, ?, ?, ?)", (page, start, start + len(word), word, word.upper()))
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        self.assertEqual(window.current_issue().original, "alpha")
        window.accept.click()
        self.assertEqual(window.current_issue().original, "bravo")
        self.assertEqual(window.editor.textCursor().selectedText(), "bravo")
        self.assertEqual(window.scan_number, 2)
        position = window.selection()
        window.accept.click()
        self.assertEqual(window.book.text, "First ALPHA reviewed.\n\nSecond BRAVO.")
        self.assertFalse(window.next_issue.isEnabled())
        self.assertEqual(window.selection(), position)

    def test_saved_commands_keep_cursor_location(self):
        self.complete("First wrng sentence.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        position = window.selection()
        self.assertNotEqual(position[0], 0)
        with patch("whole_book_ui.QInputDialog.getText", return_value=("wrung", True)):
            window.correction.click()
        self.assertEqual(window.selection(), position)

    def test_failed_rejection_does_not_advance_issue(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        review = window.current_issue()
        selection = window.selection()
        with patch("whole_book_ui.set_review_decision", side_effect=ValueError("Cannot reject")), \
                patch.object(window, "error") as error:
            window.reject.click()
        error.assert_called_once()
        self.assertEqual(window.current_issue(), review)
        self.assertEqual(window.selection(), selection)

    def test_issue_navigation_resumes_scan_following_after_manual_browsing(self):
        self.complete("First wrng.", "Second wrng.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                       "VALUES (2, 7, 11, 'wrng', 'wrong')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.browse(1)
        self.assertFalse(window.following)
        window.next_issue.click()
        self.assertEqual(window.scan_number, 1)
        self.assertTrue(window.following)
        window.next_issue.click()
        self.assertEqual(window.scan_number, 2)
        QTest.qWait(window.follow_timer.interval() + 50)
        self.assertEqual(window.scan_number, 2)
        self.assertEqual(window.editor.textCursor().selectedText(), "wrng")

    def test_issue_scan_uses_source_for_removed_and_unmapped_text(self):
        self.complete("90\n\n", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                       "VALUES (1, 0, 4, '90' || char(10) || char(10), '', 'accepted')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        removal = next(review for review in window.book.reviews if review.kind == "removal")
        for mapped in (True, False):
            with self.subTest(mapped=mapped):
                window.book = replace(window.book, reviews=tuple(
                    replace(review, start=0 if mapped else None, end=0 if mapped else None)
                    if review.id == removal.id else review for review in window.book.reviews
                ))
                window.refresh_book_lists()
                window.browse(1)
                self.assertEqual(window.scan_number, 2)
                before = window.editor.textCursor().position()
                window.issues.setCurrentRow(0)
                window.issue_selected()
                QTest.qWait(window.follow_timer.interval() + 50)
                self.assertEqual(window.scan_number, 1)
                self.assertNotIn("manual", window.scan_label.text())
                if not mapped:
                    self.assertEqual(window.editor.textCursor().position(), before)

    def test_paragraph_boundary_controls_persist_and_undo_after_reopen(self):
        self.complete("The *bright* path-", "continues **here**.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        boundary = next(review for review in window.book.reviews if review.kind == "boundary")
        window.issues.setCurrentRow(next(i for i in range(window.issues.count())
                                         if window.issues.item(i).data(Qt.ItemDataRole.UserRole) == boundary.id))
        self.assertEqual(window.current_issue().kind, "boundary")
        self.assertEqual(window.scan_number, 2)
        self.assertIn("Pages 1-2", window.boundary_status.text())
        self.assertFalse(window.continue_paragraph.isEnabled())
        window.reject.click()
        original = window.book
        self.assertTrue(window.continue_paragraph.isEnabled())
        self.assertFalse(window.accept.isEnabled())
        window.continue_paragraph.click()
        self.assertEqual(window.book.text, "The bright path- continues here.")
        self.assertFalse(window.next_issue.isEnabled())
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        reopened.history(True)
        self.assertEqual(reopened.book, original)
        reopened.history(False)
        reopened.issues.setCurrentRow(next(i for i in range(reopened.issues.count())
                                           if reopened.issues.item(i).data(Qt.ItemDataRole.UserRole) == boundary.id))
        self.assertTrue(reopened.separate_paragraphs.isEnabled())
        reopened.separate_paragraphs.click()
        self.assertEqual(reopened.book.text, original.text)

    def test_existing_boundary_warning_can_resolve_linked_word_join(self):
        self.complete("The rain-", "bow fell.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        # Existing documents have warning text but no structured boundary metadata.
        warning = next(review for review in window.book.reviews if review.kind == "boundary")
        window.command(replace(window.book, reviews=tuple(
            replace(review, details=()) if review.id == warning.id else review
            for review in window.book.reviews
        )))
        row = next(index for index in range(window.issues.count())
                   if window.issues.item(index).data(Qt.ItemDataRole.UserRole) == warning.id)
        window.issues.setCurrentRow(row)
        self.assertEqual(window.scan_number, 2)
        self.assertTrue(window.accept.isEnabled())
        self.assertFalse(window.continue_paragraph.isEnabled())
        window.accept.click()
        self.assertEqual(window.book.text, "The rainbow fell.")
        self.assertFalse(window.next_issue.isEnabled())
        self.assertTrue(all(review.status == "accepted" for review in window.book.reviews))
        window.reject.click()
        self.assertEqual(window.book.text, "The rain-\n\nbow fell.")
        self.assertTrue(window.continue_paragraph.isEnabled(), window.boundary_status.text())

    def test_boundary_with_manually_joined_word_can_be_accepted_or_split(self):
        self.complete("The rain-", "bow fell.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        start = window.book.text.index("-")
        window.command(replace_text(window.book, start, start + 3, ""))
        self.assertEqual(window.book.text, "The rainbow fell.")
        join = next(review for review in window.book.reviews if review.kind == "join")
        self.assertEqual(join.status, "stale")
        warning = next(review for review in window.book.reviews if review.kind == "boundary")
        self.select(window, warning.id)
        self.assertEqual(window.accept.text(), "Join word")
        self.assertTrue(window.accept.isEnabled())
        self.assertTrue(window.reject.isEnabled())
        window.accept.click()
        self.assertEqual(window.book.text, "The rainbow fell.")
        self.assertEqual({review.kind: review.status for review in window.book.reviews},
                         {"join": "accepted", "boundary": "accepted"})
        self.select(window, join.id)
        window.reject.click()
        self.assertEqual(window.book.text, "The rain-\n\nbow fell.")
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)

    def test_unlocatable_boundary_join_can_be_marked_resolved(self):
        self.complete("The rain-", "bow fell.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        start = window.book.text.index("rain-")
        window.command(replace_text(window.book, start, start + 9, "storm"))
        warning = next(review for review in window.book.reviews if review.kind == "boundary")
        self.select(window, warning.id)
        self.assertEqual(window.accept.text(), "Mark resolved")
        self.assertTrue(window.accept.isEnabled())
        self.assertFalse(window.reject.isEnabled())
        self.assertIn("can no longer be located", window.boundary_status.text())
        before = window.book.text
        window.accept.click()
        self.assertEqual(window.book.text, before)
        resolved = next(review for review in window.book.reviews if review.id == warning.id)
        self.assertEqual((resolved.status, resolved.replacement), ("accepted", "manual"))
        window.history(True)
        self.assertEqual(next(r for r in window.book.reviews if r.id == warning.id).status, "pending")

    def select(self, window, identifier):
        window.issues.setCurrentRow(next(i for i in range(window.issues.count())
                                         if window.issues.item(i).data(Qt.ItemDataRole.UserRole) == identifier))

    def test_external_revision_conflict_keeps_editor_buffer(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            save_document(db, window.revision, replace_text(window.book, 0, 0, "External "))
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        self.assertTrue(window.unsaved)
        self.assertTrue(window.editor.toPlainText().startswith("X"))
        self.assertIn("changed while editing", window.status.text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()
        self.assertTrue(window.editor.toPlainText().startswith("External "))
        window.close()

    def test_paragraph_and_scene_break_commands(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        self.position(window, 5)
        QTest.keyClick(window.editor, Qt.Key.Key_Return)
        self.assertIn("First\n\n page.", window.book.text)
        self.assertEqual(len(window.book.blocks), 3)
        self.position(window, 5)
        window.change_scene()
        self.assertTrue(any(block.kind == "scene_break" for block in window.book.blocks))
        self.assertIn("* * *", window.editor.toPlainText())
        window.history(True)
        self.assertFalse(any(block.kind == "scene_break" for block in window.book.blocks))
        window.close()

    def test_typing_style_persists_until_cursor_moves(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        self.position(window, 5)
        window.toggle_style("bold")
        QTest.keyClicks(window.editor, "XYZ")
        self.assertTrue(all(run.bold for run in window.book.runs if any(c in run.text for c in "XYZ")))
        self.assertEqual(window.editor.currentCharFormat().fontWeight(), 700)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "A")
        self.assertFalse(window.book.runs[0].bold)
        window.close()

    def test_selected_style_uses_first_selected_character(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        self.position(window, 0, 5)
        window.toggle_style("bold")
        self.position(window, 5, 6)
        window.toggle_style("bold")
        self.assertTrue(all(run.bold for run in window.book.runs if "First" in run.text or run.text == " "))
        window.close()

    def test_render_resets_typing_format_and_preserves_styles_and_blocks(self):
        self.complete("Plain **bold** and *italic*.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("quote")
        window.center_block()
        window.toggle_style("bold")
        window.render()

        def char_format(position):
            cursor = QTextCursor(window.editor.document())
            cursor.setPosition(window.projection.qt[window.projection.to_display[position]])
            cursor.setPosition(window.projection.qt[window.projection.to_display[position + 1]],
                               QTextCursor.MoveMode.KeepAnchor)
            return cursor.charFormat()

        self.assertEqual(char_format(0).fontWeight(), 400)
        self.assertFalse(char_format(0).fontItalic())
        self.assertEqual(char_format(window.book.text.index("bold")).fontWeight(), 700)
        self.assertTrue(char_format(window.book.text.index("italic")).fontItalic())
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(0)
        self.assertEqual(cursor.blockFormat().leftMargin(), 32)
        self.assertTrue(cursor.blockFormat().alignment() & Qt.AlignmentFlag.AlignHCenter)
        cursor.setPosition(window.projection.qt[window.projection.to_display[window.book.blocks[-1].start]])
        self.assertEqual(cursor.blockFormat().leftMargin(), 0)
        window.close()

    def test_classify_visual_markdown_heading_and_undo(self):
        self.complete("# **BOOK ONE: The Book of Kharnos**", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                       "VALUES (1, 26, 33, 'Kharnos', 'Kharnes')")
        window = WholeBookWindow()
        window.load_project(self.project)
        original = window.book
        self.assertEqual(original.blocks[0].kind, "heading1")
        self.assertFalse(original.blocks[0].protected)
        self.position(window, 10)
        with patch.object(window, "error") as error:
            window.part_button.click()
            error.assert_not_called()
        self.assertEqual(window.book.blocks[0].kind, "part")
        self.assertFalse(window.book.blocks[0].protected)
        self.assertTrue(window.book.text.startswith("BOOK ONE: The Book of Kharnos\n\n"))
        self.assertTrue(window.book.runs[0].bold)
        review = next(item for item in window.book.reviews if item.kind == "spelling")
        self.assertEqual(review.status, "pending")
        self.assertEqual(window.book.text[review.start:review.end], "Kharnos")
        window.history(True)
        self.assertEqual(window.book, original)
        window.history(False)
        self.assertEqual(window.book.blocks[0].kind, "part")
        window.close()

    def test_join_review_controls_and_undo(self):
        self.complete("The rain-", "bow fell.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO page_joins (left_page, right_page, left_fragment, right_fragment, "
                       "status, default_status) VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
        window = WholeBookWindow()
        window.load_project(self.project)
        index = next(i for i in range(window.issues.count()) if "join:" in window.issues.item(i).text())
        window.issues.setCurrentRow(index)
        self.assertTrue(window.accept.isEnabled())
        window.decide("accepted")
        self.assertEqual(window.book.text, "The rainbow fell.")
        window.history(True)
        self.assertEqual(window.book.text, "The rain-\n\nbow fell.")
        window.close()

    def test_unrepresentable_saved_document_disables_editor(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)
        with self.assertRaisesRegex(ValueError, "saved.*could not be displayed"):
            window.command(replace_text(window.book, 0, 0, "\r"))
        self.assertTrue(window.editor.isReadOnly())
        self.assertIsNone(window.projection)
        with core.connect(self.project) as db:
            self.assertTrue(load_document(db)[0].text.startswith("\r"))
        window.close()

    def test_recheck_finds_new_hyphen_join_and_persists_reversible_acceptance(self):
        self.complete("The rain.", "bow fell.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.command(replace_text(window.book, 8, 9, "\u2011"))
        before = window.book

        class Checker:
            def check(self, text):
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        from whole_book_ui import _SpellingThread
        worker = _SpellingThread(window.book, window.revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        window.spelling_worker = worker
        window.finish_recheck()
        self.assertEqual(window.book.text, before.text)
        join, = (review for review in window.book.reviews if review.kind == "join")
        self.assertEqual(join.status, "pending")
        row = next(index for index in range(window.issues.count())
                   if window.issues.item(index).data(Qt.ItemDataRole.UserRole) == join.id)
        window.issues.setCurrentRow(row)
        self.assertTrue(window.accept.isEnabled())
        window.accept.click()
        self.assertEqual(window.book.text, "The rainbow fell.")
        accepted = window.book
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], accepted)
            self.assertEqual(db.execute("SELECT raw_text FROM pages WHERE number=1").fetchone()[0], "The rain.")
        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        reopened.history(True)
        self.assertEqual(reopened.book.text, before.text)
        reopened.history(True)
        self.assertEqual(reopened.book, before)
        reopened.history(False)
        reopened.history(False)
        self.assertEqual(reopened.book, accepted)

    def test_recheck_removes_obsolete_issues_persistently_with_undo(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        start = window.book.text.index("wrng")
        window.command(replace_text(window.book, start, start + 4, "correct"))
        before = window.book

        class Checker:
            def check(self, text):
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        from whole_book_ui import _SpellingThread
        worker = _SpellingThread(window.book, window.revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        window.spelling_worker = worker
        window.finish_recheck()
        self.assertFalse(any(review.kind == "spelling" for review in window.book.reviews))
        self.assertIn("0 new findings; 1 obsolete issues removed", window.status.text())
        self.assertEqual(window.book.text, before.text)
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        self.assertEqual(window.book, before)

    def test_recheck_uses_book_and_discards_changed_revision(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        window.load_project(self.project)

        class Checker:
            def check(self, text):
                return [(0, 5, "First", "Initial")] if text.startswith("First") else []

        @contextmanager
        def fake_server():
            yield Checker()

        with patch("language_tool.language_tool", fake_server):
            window.start_recheck()
            for _ in range(100):
                if window.spelling_worker is None:
                    break
                QTest.qWait(20)
            self.assertIsNone(window.spelling_worker)
        self.assertTrue(any(review.original == "First" for review in window.book.reviews))
        window.history(True)
        from whole_book_ui import _SpellingThread
        worker = _SpellingThread(window.book, window.revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        window.spelling_worker = worker
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        window.finish_recheck()
        self.assertIn("discarded", window.status.text())
        self.assertFalse(any(review.original == "First" for review in window.book.reviews))
        window.close()


if __name__ == "__main__":
    unittest.main()
