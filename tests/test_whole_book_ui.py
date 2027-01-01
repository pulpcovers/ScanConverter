import os
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QEvent, QMimeData, QProcess, QThread, Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox
from PIL import Image
from spellchecker import SpellChecker

import core
from book_document import (
    Block, BookText, PageMarker, Review, TextRun, load_document, replace_text, save_document, set_dictionary,
)
from publication_metadata import PublicationMetadata, load_metadata, read_cover, save_metadata
from project_files import read_project_file
from whole_book_ui import BookMetadataDialog, WholeBookWindow, _Projection, _changed_span


class ChangedSpanTests(unittest.TestCase):
    def test_insert_delete_and_replace_across_chunk_boundary(self):
        original = "a" * 4095 + "😀" + "b" * 4100
        for start, end, replacement in ((4095, 4095, "XY"), (4095, 4097, ""), (4096, 4098, "🦊")):
            changed = original[:start] + replacement + original[end:]
            first, old_end, new_end = _changed_span(original, changed)
            self.assertEqual(original[:first] + changed[first:new_end] + original[old_end:], changed)
            self.assertEqual((first, old_end, new_end), (start, end, start + len(replacement)))


class ProjectionTests(unittest.TestCase):
    def test_sparse_scene_mapping_matches_character_by_character_projection(self):
        books = (
            BookText((TextRun("A😀B"),), (PageMarker(1, 0),)),
            BookText((), (PageMarker(1, 0),), (Block("s", "scene_break", 0, 0),)),
            BookText((TextRun("\n\nA😀\n\n\n\nB𝄞\n\n"),), (PageMarker(1, 0),), (
                Block("s1", "scene_break", 0, 0), Block("a", "paragraph", 2, 4),
                Block("s2", "scene_break", 6, 6), Block("b", "paragraph", 8, 10),
                Block("s3", "scene_break", 12, 12),
            )),
            BookText((TextRun("\n\n\n\nX\n\n"),), (PageMarker(1, 0),), (
                Block("s1", "scene_break", 0, 0), Block("s2", "scene_break", 2, 2),
                Block("p", "paragraph", 4, 5), Block("s3", "scene_break", 7, 7),
            )),
        )
        for book in books:
            with self.subTest(text=book.text):
                scenes = {block.start for block in book.blocks if block.kind == "scene_break"}
                chars, synthetic = [], []
                to_model, to_display = [0], []
                for position in range(len(book.text) + 1):
                    if position in scenes:
                        chars.extend("* * *")
                        synthetic.extend([True] * 5)
                        to_model.extend([position] * 5)
                    to_display.append(len(chars))
                    if position < len(book.text):
                        chars.append(book.text[position])
                        synthetic.append(False)
                        to_model.append(position + 1)
                projection = _Projection(book)
                self.assertEqual(projection.text, "".join(chars))
                self.assertEqual([projection.display_position(i) for i in range(len(to_display))], to_display)
                self.assertEqual([projection.model_position(i) for i in range(len(to_model))], to_model)
                for first in range(len(to_model)):
                    for last in range(first, len(to_model)):
                        invalid = (any(synthetic[first:last]) or
                                   first == last and 0 < first < len(synthetic)
                                   and synthetic[first - 1] and synthetic[first])
                        if invalid:
                            with self.assertRaisesRegex(ValueError, "scene-break"):
                                projection.selection(projection.qt[first], projection.qt[last])
                        else:
                            self.assertEqual(projection.selection(projection.qt[first], projection.qt[last]),
                                             (to_model[first], to_model[last]))
                for i, char in enumerate(projection.text):
                    if ord(char) > 0xFFFF:
                        with self.assertRaisesRegex(ValueError, "Unicode"):
                            projection.python_position(projection.qt[i] + 1)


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
        cursor.setPosition(projection.qt[projection.display_position(start)])
        if end is not None:
            cursor.setPosition(projection.qt[projection.display_position(end)], QTextCursor.MoveMode.KeepAnchor)
        window.editor.setTextCursor(cursor)

    def test_import_registers_project_and_reopens_current_editor(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        projects = Path(self.temporary.name) / "projects"
        window = WholeBookWindow()
        self.addCleanup(window.close)
        with patch("whole_book_ui.PROJECTS", projects), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(fixture), "")), \
                patch("app.Preflight.exec", return_value=QDialog.DialogCode.Accepted), \
                patch.object(QInputDialog, "getText", return_value=("My Book", True)) as prompt:
            window.import_file()
        self.assertEqual(prompt.call_args.kwargs["text"], "galaxy-sample")
        project = window.project
        self.assertIsNotNone(project)
        project_file = projects / "My Book.scanproject"
        self.assertEqual(read_project_file(project_file), project.resolve())
        self.assertEqual(window.windowTitle(), "ScanConverter - My Book")
        self.assertEqual(window.pages.count(), len(core.inspect_source(fixture).pages))
        self.assertFalse(window.image.pixmap().isNull())
        with core.connect(project) as db:
            self.assertEqual(db.execute("SELECT value FROM metadata WHERE key='book_document_model'").fetchone()[0],
                             "1")
        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        with patch("whole_book_ui.PROJECTS", projects), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(project_file), "")) as dialog:
            reopened.open_project()
        self.assertEqual(dialog.call_args.args[2], str(projects))
        self.assertEqual(reopened.project, project.resolve())
        self.assertEqual(reopened.windowTitle(), "ScanConverter - My Book")
        self.assertFalse(reopened.image.pixmap().isNull())

    def test_cancelled_import_does_not_create_project(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        projects = Path(self.temporary.name) / "projects"
        before = set(core.WORKSPACES.iterdir())
        window = WholeBookWindow()
        self.addCleanup(window.close)
        with patch("whole_book_ui.PROJECTS", projects), \
                patch("app.Preflight.exec", return_value=QDialog.DialogCode.Accepted), \
                patch.object(QInputDialog, "getText", return_value=("", False)):
            window.import_source(fixture)
        self.assertIsNone(window.project)
        self.assertEqual(set(core.WORKSPACES.iterdir()), before)
        self.assertFalse(projects.exists())
        with patch("app.Preflight.exec", return_value=QDialog.DialogCode.Rejected), \
                patch.object(QInputDialog, "getText") as prompt:
            window.import_source(fixture)
        prompt.assert_not_called()
        self.assertEqual(set(core.WORKSPACES.iterdir()), before)

    def test_failed_registration_reports_created_workspace(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        before = set(core.WORKSPACES.iterdir())
        window = WholeBookWindow()
        self.addCleanup(window.close)
        with patch("app.Preflight.exec", return_value=QDialog.DialogCode.Accepted), \
                patch.object(QInputDialog, "getText", return_value=("Book", True)), \
                patch("whole_book_ui.create_project_file", side_effect=OSError("locked")), \
                patch.object(window, "error") as error:
            window.import_source(fixture)
        saved, = set(core.WORKSPACES.iterdir()) - before
        self.assertTrue((saved / "project.sqlite3").is_file())
        self.assertIn(str(saved), str(error.call_args.args[1]))
        self.assertIn("project file failed: locked", str(error.call_args.args[1]))
        self.assertIsNone(window.project)

    def test_cancelled_or_invalid_project_open_preserves_current_book(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        book = window.book
        projects = Path(self.temporary.name) / "projects"
        projects.mkdir()
        broken = projects / "Broken.scanproject"
        broken.write_text('{"version": 1, "database": "missing/project.sqlite3"}', encoding="utf-8")
        with patch("whole_book_ui.PROJECTS", projects), \
                patch.object(QFileDialog, "getOpenFileName", side_effect=[("", ""), (str(broken), "")]), \
                patch.object(window, "error") as error:
            window.open_project()
            error.assert_not_called()
            window.open_project()
        self.assertIn("database is missing", str(error.call_args.args[1]))
        self.assertEqual((window.project, window.book), (self.project, book))
        self.assertFalse((projects / "missing").exists())

    def test_pdf_zip_and_folder_import_process_and_reopen(self):
        root = Path(self.temporary.name)
        folder = root / "Scans.edition"
        folder.mkdir()
        for name in ("page1.png", "page2.png"):
            Image.new("RGB", (20, 30), "white").save(folder / name)
        archive = root / "Book.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for name in ("page1.png", "page2.png"):
                output.write(folder / name, name)
        pdf = root / "Book.pdf"
        document = core.pdfium.PdfDocument.new()
        try:
            for _ in range(2):
                page = document.new_page(144, 72)
                page.close()
            document.save(str(pdf))
        finally:
            document.close()
        projects = root / "projects"

        def accept_range(dialog):
            dialog.first.setValue(2)
            dialog.last.setValue(2)
            return QDialog.DialogCode.Accepted

        for source in (folder, archive, pdf):
            with self.subTest(source=source.name):
                window = WholeBookWindow()
                self.addCleanup(window.close)
                with patch("whole_book_ui.PROJECTS", projects), \
                        patch.object(QFileDialog, "getOpenFileName", return_value=(str(source), "")), \
                        patch.object(QFileDialog, "getExistingDirectory", return_value=str(source)), \
                        patch("app.Preflight.exec", accept_range), \
                        patch.object(QInputDialog, "getText", return_value=(source.name, True)) as prompt:
                    window.import_folder() if source.is_dir() else window.import_file()
                self.assertEqual(prompt.call_args.kwargs["text"], source.name if source.is_dir() else source.stem)
                project = window.project
                self.assertIsNotNone(project)
                self.assertEqual(window.pages.count(), 1)
                self.assertEqual(window.pages.currentItem().data(Qt.ItemDataRole.UserRole), 2)
                self.assertFalse(window.image.pixmap().isNull())
                if source.is_dir():
                    (source / "page1.png").unlink()
                    (source / "page2.png").unlink()
                    source.rmdir()
                else:
                    source.unlink()
                core.process_page(project, 2, SpellChecker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("the quik fox", "raw")),
                    spelling=lambda text: [(4, 8, "quik", "quick")])
                window.initialize()
                window.next_issue.click()
                window.accept.click()
                self.assertEqual(window.book.text, "the quick fox")
                project_file = next(path for path in projects.iterdir() if read_project_file(path) == project.resolve())
                reopened = WholeBookWindow()
                self.addCleanup(reopened.close)
                with patch("whole_book_ui.PROJECTS", projects), \
                        patch.object(QFileDialog, "getOpenFileName", return_value=(str(project_file), "")):
                    reopened.open_project()
                self.assertEqual(reopened.book.text, "the quick fox")
                self.assertFalse(reopened.image.pixmap().isNull())

    def test_cancelled_folder_and_invalid_pdf_import(self):
        root = Path(self.temporary.name)
        window = WholeBookWindow()
        self.addCleanup(window.close)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=""), \
                patch("app.Preflight.exec") as preflight:
            window.import_folder()
        preflight.assert_not_called()
        source = root / "damaged.pdf"
        source.write_bytes(b"not a pdf")
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(source), "")), \
                patch.object(window, "error") as error:
            window.import_file()
        self.assertIn("Cannot read PDF", str(error.call_args.args[1]))
        self.assertIsNone(window.project)

    def test_opening_legacy_history_preserves_book_and_clears_undo(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        edited = replace_text(original, 0, 1, "X")
        window.command(edited)
        window.close()
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE legacy_document (
                id INTEGER PRIMARY KEY, version INTEGER NOT NULL, revision INTEGER NOT NULL,
                history_cursor INTEGER NOT NULL, content TEXT NOT NULL
            )""")
            db.execute("INSERT INTO legacy_document SELECT id, version, revision, history_cursor, content "
                       "FROM book_document")
            db.execute("DROP TABLE book_document")
            db.execute("ALTER TABLE legacy_document RENAME TO book_document")

        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        self.assertEqual(reopened.book, edited)
        with core.connect(self.project) as db:
            self.assertEqual(db.execute("SELECT history_cursor FROM book_document").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM book_document_history").fetchone()[0], 0)
        reopened.command(replace_text(edited, 1, 2, "Y"))
        reopened.history(True)
        self.assertEqual(reopened.book, edited)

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

    def test_import_and_export_dialogs_are_released(self):
        def released():
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            return window.findChildren(QDialog), window.findChildren(QThread)

        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        window = WholeBookWindow()
        self.addCleanup(window.close)
        with patch("whole_book_ui.PROJECTS", Path(self.temporary.name) / "projects"), \
                patch("app.Preflight.exec", return_value=QDialog.DialogCode.Rejected):
            window.import_source(fixture)
        self.assertEqual(released(), ([], []))
        self.complete()
        window.load_project(self.project)
        destination = Path(self.temporary.name) / "released.md"
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", return_value=(str(destination), "")), \
                patch.object(window, "error") as error:
            window.export_book("md")
        error.assert_not_called()
        self.assertTrue(destination.is_file())
        self.assertEqual(released(), ([], []))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", return_value=(str(destination), "")), \
                patch("whole_book_ui.export_document", side_effect=OSError("disk full")), \
                patch.object(window, "error") as error:
            window.export_book("md")
        self.assertIn("disk full", str(error.call_args))
        self.assertEqual(released(), ([], []))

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
        window.save_timer.setInterval(10000)
        self.position(window, len("Temple"))
        QTest.keyClick(window.editor, Qt.Key.Key_Return)
        QTest.keyClicks(window.editor, "New text")
        self.application.processEvents()
        self.assertIn("Saving", window.status.text())
        offset = window.book.text.index("New text")
        block = next(b for b in window.book.blocks if b.start <= offset < b.end)
        self.assertEqual(block.kind, "paragraph")
        self.assertFalse(window.style_at(offset + 1)[0])
        self.position(window, offset, offset + 1)
        self.assertLess(window.editor.textCursor().charFormat().fontWeight(), 700)

    def assert_typed_style_matches_display(self, first, anchor, expected_italic, italicize_before=False):
        self.complete(first=first, second="Tail.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.save_timer.setInterval(10000)
        offset = window.book.text.index(anchor)
        if italicize_before:
            self.position(window, 0, offset)
            window.toggle_style("italic")
            self.assertTrue(window.style_at(offset)[1])
        self.position(window, offset)
        QTest.keyClicks(window.editor, "Z")
        self.assertEqual(window.book.text[offset:offset + 2], "Z" + anchor[0])
        self.position(window, offset, offset + 1)
        self.assertEqual(window.editor.textCursor().charFormat().fontItalic(), expected_italic)
        self.assertEqual(window.style_at(offset, prefer_previous=False), (False, expected_italic))
        window.render()
        self.position(window, offset, offset + 1)
        self.assertEqual(window.editor.textCursor().charFormat().fontItalic(), expected_italic)

    def test_typing_at_start_of_italic_paragraph_after_plain_one_stays_italic(self):
        self.assert_typed_style_matches_display("Plain words.\n\n*Italic words.*", "Italic", True)

    def test_typing_at_start_of_plain_paragraph_after_italic_one_stays_plain(self):
        self.assert_typed_style_matches_display("Italic words.\n\nPlain words.", "Plain", False, italicize_before=True)

    def test_typing_at_start_of_book_matches_display(self):
        # Qt formats text typed at document start from the first block's format, not the first character.
        self.assert_typed_style_matches_display("*Italic* words.", "Italic", False)

    def test_typing_after_line_break_matches_display(self):
        self.complete(first="Plain line *Italic line*", second="Tail.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.save_timer.setInterval(10000)
        offset = window.book.text.index("Italic")
        self.position(window, offset - 1, offset)
        QTest.keyClick(window.editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(window.book.text[offset - 1:offset + 1], "\nI")
        self.position(window, offset)
        QTest.keyClicks(window.editor, "Z")
        self.assertEqual(window.book.text[offset - 1:offset + 2], "\nZI")
        self.position(window, offset, offset + 1)
        self.assertTrue(window.editor.textCursor().charFormat().fontItalic())
        self.assertEqual(window.style_at(offset, prefer_previous=False), (False, True))
        window.render()
        self.position(window, offset, offset + 1)
        self.assertTrue(window.editor.textCursor().charFormat().fontItalic())

    def test_typing_after_style_boundary_in_word_uses_previous_style(self):
        self.complete(first="*Ital*ic words.", second="Tail.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.save_timer.setInterval(10000)
        offset = window.book.text.index("ic words")
        self.position(window, offset)
        QTest.keyClicks(window.editor, "Q")
        self.assertEqual(window.book.text[offset - 4:offset + 3], "ItalQic")
        self.assertEqual(window.style_at(offset, prefer_previous=False), (False, True))
        self.assertEqual(window.style_at(offset + 1, prefer_previous=False), (False, False))
        self.position(window, offset, offset + 1)
        self.assertTrue(window.editor.textCursor().charFormat().fontItalic())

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
        position = window.projection.qt[window.projection.display_position(len(window.book.text) // 2)]
        block = document.findBlock(position)
        self.assertTrue(block.text())
        self.assertGreater(layout.blockBoundingRect(block).height(), 0)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

    def test_ocr_gating_and_persistent_text_review_undo(self):
        window = WholeBookWindow()
        window.load_project(self.project)
        self.assertTrue(window.editor.isReadOnly())
        self.assertIsNone(window.book)
        self.assertIn("Complete all selected pages", window.status.text())
        self.assertNotIn("Failed OCR", window.status.text())
        self.assertTrue(window.page_error.isHidden())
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
        window.flush_pending()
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

    def test_switching_to_unprocessed_project_clears_previous_book_views(self):
        self.complete("A wrng rain-", "bow fell.")
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        pending = core.create_project(fixture, core.inspect_source(fixture), 1, 2,
                                      "Pending book", whole_book=True)
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        original = window.book
        boundary = next(review for review in original.reviews if review.kind == "boundary")
        window.issues.setCurrentRow(next(i for i in range(window.issues.count())
                                         if window.issues.item(i).data(Qt.ItemDataRole.UserRole) == boundary.id))
        self.assertGreater(window.outline.count(), 0)
        self.assertGreater(window.issues.count(), 0)
        self.assertTrue(window.boundary_status.text())

        window.load_project(pending)
        self.assertIsNone(window.book)
        self.assertEqual(window.editor.toPlainText(), "")
        self.assertEqual(window.issues.count(), 0)
        self.assertEqual(window.outline.count(), 0)
        self.assertEqual(window.issue_rows, [])
        self.assertEqual(window.outline_rows, [])
        self.assertEqual(window.pending_issue_rows, [])
        self.assertEqual(window.boundary_status.text(), "")
        self.assertTrue(window.boundary_controls.isHidden())
        self.assertFalse(window.next_issue.isEnabled())
        self.assertTrue(window.process_button.isEnabled())

        with core.connect(pending) as db:
            db.execute("UPDATE pages SET status='complete', raw_text='New page.' WHERE number=1")
            db.execute("UPDATE pages SET status='complete', raw_text='Another page.' WHERE number=2")
        window.initialize()
        self.assertEqual(window.book.text, "New page.\n\nAnother page.")
        self.assertEqual(window.outline.count(), 0)
        self.assertFalse(any("wrng" in window.issues.item(i).text() for i in range(window.issues.count())))
        window.load_project(self.project)
        self.assertEqual(window.book, original)
        self.assertGreater(window.outline.count(), 0)

    def test_switching_projects_does_not_preserve_matching_issue_selection(self):
        self.complete()
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        other = core.create_project(fixture, core.inspect_source(fixture), 1, 2,
                                    "Other book", whole_book=True)
        with core.connect(other) as db:
            db.execute("UPDATE pages SET status='complete', raw_text='Other wrng text.' WHERE number=1")
            db.execute("UPDATE pages SET status='complete', raw_text='Second page.' WHERE number=2")
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                       "VALUES (1, 6, 10, 'wrng', 'wrong')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        old_id = window.current_issue().id
        window.load_project(self.project)
        self.assertEqual(window.current_issue().id, old_id)

        with patch("whole_book_ui.core.project_source_path", side_effect=ValueError("Invalid source")):
            with self.assertRaisesRegex(ValueError, "Invalid source"):
                window.load_project(other)
        self.assertEqual(window.current_issue().id, old_id)
        window.load_project(other)
        self.assertIsNone(window.current_issue())
        self.assertTrue(any(window.issues.item(i).data(Qt.ItemDataRole.UserRole) == old_id
                            for i in range(window.issues.count())))
        self.assertFalse(window.accept.isEnabled())
        window.next_issue.click()
        self.assertEqual(window.current_issue().id, old_id)
        self.assertTrue(window.book.text.startswith("Other wrng"))

    def test_switching_to_book_that_cannot_initialize_clears_previous_view(self):
        self.complete()
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        other = core.create_project(fixture, core.inspect_source(fixture), 1, 2,
                                    "Broken book", whole_book=True)
        with core.connect(other) as db:
            db.execute("UPDATE pages SET status='complete', raw_text=NULL")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertGreater(window.issues.count(), 0)
        window.load_project(other)
        self.assertIsNone(window.book)
        self.assertEqual(window.editor.toPlainText(), "")
        self.assertEqual(window.issues.count(), 0)
        self.assertIn("initialization unavailable", window.status.text())

    def test_reopening_same_project_without_document_clears_previous_view(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertGreater(window.issues.count(), 0)
        with core.connect(self.project) as db:
            db.execute("DROP TABLE book_document")
            db.execute("UPDATE pages SET status='pending'")
        window.load_project(self.project)
        self.assertIsNone(window.book)
        self.assertEqual(window.editor.toPlainText(), "")
        self.assertEqual(window.issues.count(), 0)
        self.assertEqual(window.pending_issue_rows, [])

    def test_project_without_pages_does_not_show_previous_scan(self):
        self.complete()
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        other = core.create_project(fixture, core.inspect_source(fixture), 1, 2,
                                    "Empty book", whole_book=True)
        with core.connect(other) as db:
            db.execute("DELETE FROM pages")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertIsNotNone(window.scan_number)
        window.load_project(other)
        self.assertIsNone(window.scan_number)
        self.assertEqual(window.scan_label.text(), "No scan selected")
        self.assertEqual(window.image.text(), "Source page")
        self.assertEqual(window.pages.count(), 0)
        self.assertIn("initialization unavailable", window.status.text())

    def test_opening_failed_project_identifies_page_and_shows_error_details(self):
        with core.connect(self.project) as db:
            db.execute("UPDATE pages SET status='failed', error=? WHERE number=2",
                       ("RuntimeError: <unreadable> image",))
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertIn("Failed OCR pages: 2", window.status.text())
        self.assertIn("Process / retry pages", window.status.text())
        self.assertTrue(window.process_button.isEnabled())
        self.assertTrue(window.page_error.isHidden())
        window.pages.setCurrentRow(1)
        self.assertFalse(window.page_error.isHidden())
        self.assertEqual(window.page_error.toPlainText(), "Page 2: RuntimeError: <unreadable> image")
        window.pages.setCurrentRow(0)
        self.assertTrue(window.page_error.isHidden())
        window.show_scan(2)
        self.assertEqual(window.page_error.toPlainText(), "Page 2: RuntimeError: <unreadable> image")

    def test_processing_reports_failed_pages_and_clears_errors_after_retry(self):
        with core.connect(self.project) as db:
            db.execute("UPDATE pages SET status='failed', error='first failure' WHERE number=1")
            db.execute("UPDATE pages SET status='failed', error='second failure' WHERE number=2")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.worker_finished(0, QProcess.ExitStatus.NormalExit)
        self.assertIn("Failed OCR pages: 1, 2", window.status.text())
        self.assertIn("first failure", window.page_error.toPlainText())

        window.worker_error = "The worker stopped unexpectedly"
        window.worker_finished(1, QProcess.ExitStatus.NormalExit)
        self.assertIn("The worker stopped unexpectedly", window.status.text())
        self.assertIn("Failed OCR pages: 1, 2", window.status.text())

        self.complete("First page.", "Second page.")
        with core.connect(self.project) as db:
            db.execute("UPDATE pages SET error=NULL")
        window.worker_finished(0, QProcess.ExitStatus.NormalExit)
        self.assertIsNotNone(window.book)
        self.assertFalse(window.editor.isReadOnly())
        self.assertTrue(window.page_error.isHidden())
        self.assertNotIn("Failed OCR", window.status.text())

    def test_many_failed_pages_remain_selectable_and_missing_errors_are_explicit(self):
        with core.connect(self.project) as db:
            db.execute("UPDATE pages SET status='failed', error='failure' WHERE number <= 2")
            entry = db.execute("SELECT entry FROM pages WHERE number=2").fetchone()[0]
            db.executemany("INSERT INTO pages(number, entry, status, error) VALUES (?, ?, 'failed', NULL)",
                           [(number, entry) for number in range(3, 13)])
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertIn("Failed OCR pages: 1, 2, 3, 4, 5, 6, 7, 8, ... (12 total)", window.status.text())
        self.assertEqual(window.pages.count(), 12)
        window.pages.setCurrentRow(11)
        self.assertEqual(window.page_error.toPlainText(), "Page 12: No error details were saved.")

    def test_worker_start_failure_preserves_failed_page_summary(self):
        with core.connect(self.project) as db:
            db.execute("UPDATE pages SET status='failed', error='old failure' WHERE number=2")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        process = QProcess(window)
        window.worker = process
        window.worker_failed(QProcess.ProcessError.FailedToStart)
        self.assertIsNone(window.worker)
        self.assertIn("Processing could not start:", window.status.text())
        self.assertIn("Failed OCR pages: 2", window.status.text())
        self.assertTrue(window.process_button.isEnabled())

    def test_editor_undo_redo_shortcuts_use_persistent_history(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.show()
        window.activateWindow()
        window.load_project(self.project)
        window.editor.setFocus()
        self.application.processEvents()
        self.assertTrue(window.editor.hasFocus())
        original = window.book
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        edited = window.book
        self.assertEqual(edited.text, "X" + original.text)

        QTest.keyClick(window.editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(window.book, original)
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], original)
        QTest.keyClick(window.editor, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(window.book, edited)
        QTest.keyClick(window.editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(window.book, original)
        QTest.keyClick(window.editor, Qt.Key.Key_Z,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(window.book, edited)
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], edited)

    def test_typing_is_saved_after_pause_as_one_undoable_change(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original, revision = window.book, window.revision
        self.position(window, 0)
        QTest.keyClicks(window.editor, "ABC")
        self.assertTrue(window.book.text.startswith("ABC"))
        self.assertIn("Saving", window.status.text())
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db), (original, revision))
        QTest.qWait(window.save_timer.interval() + 200)
        self.assertIsNone(window.pending_base)
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db), (window.book, revision + 1))
        window.history(True)
        self.assertEqual(window.book, original)
        window.history(False)
        self.assertTrue(window.book.text.startswith("ABC"))

    def test_pending_typing_is_flushed_before_command_and_close(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        self.position(window, 0)
        QTest.keyClicks(window.editor, "ABC")
        window.change_kind("quote")
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        self.assertEqual(window.book.blocks[0].kind, "paragraph")
        self.assertTrue(window.book.text.startswith("ABC"))
        window.history(True)
        self.assertEqual(window.book, original)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        saved = window.book
        window.close()
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], saved)

    def test_pending_typing_survives_an_invalid_edit(self):
        self.complete("First paragraph.\n\nA `code` sample.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        protected = next(block for block in window.book.blocks if block.protected)
        self.position(window, protected.start + 1)
        QTest.keyClicks(window.editor, "Y")
        self.assertTrue(window.unsaved)
        window.save_pending()
        self.assertTrue(window.unsaved)
        with core.connect(self.project) as db:
            saved, _ = load_document(db)
        self.assertTrue(saved.text.startswith("XFirst paragraph."))
        self.assertNotIn("Y", saved.text)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()
        self.assertEqual(window.book, saved)

    def test_pending_save_conflict_prevents_close_without_confirmation(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "Local")
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            save_document(db, window.revision, replace_text(window.pending_base, 0, 0, "External "))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.assertFalse(window.close())
        self.assertTrue(window.unsaved)
        self.assertTrue(window.editor.toPlainText().startswith("Local"))
        self.assertIn("changed while editing", window.status.text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()
        self.assertTrue(window.book.text.startswith("External "))

    def test_command_does_not_run_if_pending_save_conflicts(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "Local")
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            save_document(db, window.revision, replace_text(window.pending_base, 0, 0, "External "))
        with patch.object(window, "error") as error:
            window.change_kind("quote")
        error.assert_called_once()
        self.assertTrue(window.unsaved)
        self.assertFalse(window.undo_button.isEnabled())
        self.assertEqual(window.book.blocks[0].kind, "paragraph")
        self.assertTrue(window.editor.toPlainText().startswith("Local"))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()

    def test_pending_typing_is_flushed_before_reopening_project(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "Local")
        edited = window.book
        window.load_project(self.project)
        self.assertEqual(window.book, edited)
        self.assertIsNone(window.pending_base)

    def test_history_keeps_cursor_and_view_near_edit(self):
        paragraph = "A paragraph with enough text to occupy a line."
        self.complete("\n\n".join([paragraph] * 100), "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.resize(900, 600)
        window.show()
        window.load_project(self.project)
        self.application.processEvents()
        position = window.book.blocks[70].start + 8
        self.position(window, position)
        window.editor.ensureCursorVisible()
        self.application.processEvents()
        QTest.keyClicks(window.editor, "X")
        before_scroll = window.editor.verticalScrollBar().value()
        self.assertGreater(before_scroll, 0)

        window.history(True)
        self.application.processEvents()
        self.assertEqual(window.selection(), (position, position))
        self.assertAlmostEqual(window.editor.verticalScrollBar().value(), before_scroll, delta=30)
        window.history(False)
        self.application.processEvents()
        self.assertEqual(window.selection(), (position + 1, position + 1))
        self.assertAlmostEqual(window.editor.verticalScrollBar().value(), before_scroll, delta=30)

    def test_local_history_updates_display_in_place_and_structural_history_redraws(self):
        from book_document import set_style

        self.complete("Plain words here.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.command(set_style(window.book, 6, 11, italic=True))
        original = window.book
        self.position(window, 8)
        QTest.keyClicks(window.editor, "XY")
        window.flush_pending()
        edited = window.book

        def italic_at(position):
            cursor = window.editor.textCursor()
            cursor.setPosition(window.projection.qt[window.projection.display_position(position)])
            return cursor.charFormat().fontItalic()

        with patch.object(window, "render", wraps=window.render) as render:
            window.history(True)
            self.assertEqual(window.book, original)
            self.assertEqual(window.editor.toPlainText(), _Projection(original).text)
            self.assertEqual([italic_at(i) for i in (6, 9, 11, 12)], [False, True, True, False])
            self.assertEqual(window.selection(), (8, 8))
            window.history(False)
            self.assertEqual(window.book, edited)
            self.assertEqual(window.editor.toPlainText(), _Projection(edited).text)
            self.assertTrue(italic_at(10))
            render.assert_not_called()
            window.change_kind("quote")
            window.history(True)
            render.assert_called()
        self.assertEqual(window.book, edited)
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db), (edited, window.revision))

    def test_history_maps_reversed_selection_when_text_before_it_changes(self):
        self.complete("First paragraph. Later text remains.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        window.command(replace_text(original, 1, 1, "INSERT"))
        start = window.book.text.index("Later")
        cursor = window.editor.textCursor()
        cursor.setPosition(start + 5)
        cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
        window.editor.setTextCursor(cursor)

        window.history(True)
        self.assertEqual(window.editor.textCursor().selectedText(), "Later")
        self.assertGreater(window.editor.textCursor().anchor(), window.editor.textCursor().position())
        self.assertEqual(window.selection(), (start - 6, start - 1))
        window.history(False)
        self.assertEqual(window.editor.textCursor().selectedText(), "Later")
        self.assertGreater(window.editor.textCursor().anchor(), window.editor.textCursor().position())
        self.assertEqual(window.selection(), (start, start + 5))

    def test_history_maps_unicode_selection_after_reopening(self):
        self.complete("First 😀 paragraph. Later text remains.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        window.command(replace_text(original, 1, 1, "🦊ABC"))
        window.close()

        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        start = reopened.book.text.index("Later")
        self.position(reopened, start, start + 5)
        reopened.history(True)
        self.assertEqual(reopened.editor.textCursor().selectedText(), "Later")
        self.assertEqual(reopened.selection(), (start - 4, start + 1))
        reopened.history(False)
        self.assertEqual(reopened.editor.textCursor().selectedText(), "Later")
        self.assertEqual(reopened.selection(), (start, start + 5))

    def test_history_handles_cursor_inside_scene_break_display(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 5)
        window.change_scene()
        display_position = window.editor.toPlainText().index("* * *") + 2
        cursor = window.editor.textCursor()
        cursor.setPosition(display_position)
        window.editor.setTextCursor(cursor)
        with patch.object(window, "error") as error:
            window.history(True)
            error.assert_not_called()
        self.assertFalse(any(block.kind == "scene_break" for block in window.book.blocks))
        self.assertEqual(window.selection(), (5, 5))
        window.history(False)
        self.assertTrue(any(block.kind == "scene_break" for block in window.book.blocks))
        self.assertEqual(window.selection(), (9, 9))

    def test_undo_shortcut_keeps_working_outside_editor(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.show()
        window.activateWindow()
        window.load_project(self.project)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        window.issues.setFocus()
        self.application.processEvents()
        self.assertTrue(window.issues.hasFocus())
        QTest.keyClick(window.issues, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(window.book.text.startswith("A wrng"))

    def test_undo_shortcut_preserves_unsaved_buffer(self):
        self.complete("A `code` sample.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.show()
        window.activateWindow()
        window.load_project(self.project)
        self.position(window, 0)
        window.editor.setFocus()
        QTest.keyClicks(window.editor, "X")
        self.assertTrue(window.unsaved)
        buffer = window.editor.toPlainText()
        revision = window.revision
        QTest.keyClick(window.editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(window.unsaved)
        self.assertEqual(window.editor.toPlainText(), buffer)
        self.assertEqual(window.revision, revision)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()

    def test_adjacent_punctuation_preserves_suggestion_through_reopen_and_undo(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, window.book.text.index("wrng") + len("wrng"))
        QTest.keyClicks(window.editor, "!")
        window.close()

        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        self.assertEqual(reopened.book.reviews[0].status, "pending")
        reopened.issues.setCurrentRow(0)
        reopened.decide("accepted")
        self.assertTrue(reopened.book.text.startswith("A wrong!"))
        reopened.history(True)
        self.assertTrue(reopened.book.text.startswith("A wrng!"))
        self.assertEqual(reopened.book.reviews[0].status, "pending")
        reopened.history(False)
        self.assertTrue(reopened.book.text.startswith("A wrong!"))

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

    def test_removed_header_can_be_restored_before_text_typed_at_its_anchor(self):
        self.complete("2.\n\nBody text.", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                       "VALUES (1, 0, 4, '2.' || char(10) || char(10), '', 'accepted')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "New ")
        edited = window.book
        removal = next(review for review in edited.reviews if review.kind == "removal")
        self.assertEqual((removal.status, removal.start, removal.end), ("accepted", 0, 0))
        window.close()

        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        self.assertEqual(reopened.book, edited)
        issue = next(index for index in range(reopened.issues.count())
                     if reopened.issues.item(index).data(Qt.ItemDataRole.UserRole) == removal.id)
        reopened.issues.setCurrentRow(issue)
        self.assertTrue(reopened.reject.isEnabled())
        with patch.object(reopened, "error") as error:
            reopened.reject.click()
        error.assert_not_called()
        restored = reopened.book
        self.assertTrue(restored.text.startswith("2.\n\nNew Body text."))
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], restored)
        reopened.history(True)
        self.assertEqual(reopened.book, edited)
        reopened.history(False)
        self.assertEqual(reopened.book, restored)
        reopened.accept.click()
        self.assertEqual(reopened.book.text, edited.text)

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

    def test_typing_reuses_issue_items_and_updates_outline_positions(self):
        first = "First heading.\n\nA wrng sentence. Later typo."
        second = "Second heading.\n\nEnding."
        self.complete(first, second)
        with core.connect(self.project) as db:
            start = first.index("typo")
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                       "VALUES (1, ?, ?, 'typo', 'type')", (start, start + 4))
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        self.position(window, window.book.text.index("Second heading."))
        window.change_kind("chapter")

        window.issues.setCurrentRow(0)
        selected = window.current_issue().id
        issue_item = window.issues.item(0)
        first_heading = window.outline.item(0)
        second_heading = window.outline.item(1)
        old_position = second_heading.data(Qt.ItemDataRole.UserRole)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        QTest.qWait(window.lists_timer.interval() + 50)

        self.assertIs(window.issues.item(0), issue_item)
        self.assertEqual(window.current_issue().id, selected)
        self.assertIs(window.outline.item(0), first_heading)
        self.assertIs(window.outline.item(1), second_heading)
        self.assertEqual(first_heading.text(), "Chapter: XFirst heading.")
        self.assertEqual(second_heading.data(Qt.ItemDataRole.UserRole), old_position + 1)
        window.next_issue.click()
        self.assertEqual(window.editor.textCursor().selectedText(), "typo")

        self.position(window, window.book.text.index("wrng") + 1)
        QTest.keyClicks(window.editor, "X")
        QTest.qWait(window.lists_timer.interval() + 50)
        self.assertEqual(window.current_issue().original, "typo")
        self.assertEqual(window.pending_issue_rows, [0])
        self.assertIn("[stale] spelling: wrng", window.issues.item(1).text())
        window.next_issue.click()
        self.assertEqual(window.editor.textCursor().selectedText(), "typo")

    def test_typing_updates_boundary_preview_without_rebuilding_issue(self):
        self.complete("First alpha rain-", "bow bravo.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        row = next(i for i in range(window.issues.count()) if "boundary:" in window.issues.item(i).text())
        boundary_item = window.issues.item(row)
        self.assertIn("bow bravo.", boundary_item.text())
        self.position(window, len(window.book.text))
        QTest.keyClicks(window.editor, "!")
        QTest.qWait(window.lists_timer.interval() + 50)
        self.assertIs(window.issues.item(row), boundary_item)
        self.assertIn("bow bravo.!", boundary_item.text())

    def test_navigation_refreshes_deferred_lists_before_using_them(self):
        first = "First heading.\n\nA wrng sentence. Later typo."
        second = "Second heading.\n\nEnding."
        self.complete(first, second)
        with core.connect(self.project) as db:
            start = first.index("typo")
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                       "VALUES (1, ?, ?, 'typo', 'type')", (start, start + 4))
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        self.position(window, window.book.text.index("Second heading."))
        window.change_kind("chapter")

        self.position(window, 0)
        QTest.keyClicks(window.editor, "XY")
        self.assertTrue(window.lists_timer.isActive())
        heading = window.book.text.index("Second heading.")
        self.assertEqual(window.outline.item(1).data(Qt.ItemDataRole.UserRole), heading - 2)
        window.go_to_outline(window.outline.item(1))
        self.assertEqual(window.selection(), (heading, heading))
        self.assertFalse(window.lists_timer.isActive())
        self.assertEqual(window.outline.item(1).data(Qt.ItemDataRole.UserRole), heading)

        window.issues.setCurrentRow(1)
        self.assertEqual(window.current_issue().original, "typo")
        self.position(window, window.book.text.index("wrng") + 1)
        QTest.keyClicks(window.editor, "X")
        self.assertEqual(window.pending_issue_rows, [0, 1])
        window.next_issue.click()
        self.assertEqual(window.pending_issue_rows, [0])
        self.assertIn("[stale] spelling: wrng", window.issues.item(1).text())
        self.assertEqual(window.editor.textCursor().selectedText(), "typo")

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
        window.save_pending()
        self.assertTrue(window.unsaved)
        self.assertTrue(window.editor.toPlainText().startswith("X"))
        self.assertIn("changed while editing", window.status.text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()
        self.assertTrue(window.editor.toPlainText().startswith("External "))
        window.close()

    def test_typing_between_paragraphs_creates_saved_paragraph(self):
        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        first_id, second_id = (block.id for block in window.book.blocks[:2])
        self.position(window, window.book.blocks[0].end + 1)
        QTest.keyClicks(window.editor, "New")
        self.assertFalse(window.unsaved, window.status.text())
        self.assertTrue(window.book.text.startswith("First paragraph.\n\nNew\n\nSecond paragraph."))
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertEqual([block.id for block in (window.book.blocks[0], window.book.blocks[2])],
                         [first_id, second_id])
        self.assertEqual(window.book.blocks[1].kind, "paragraph")
        self.assertEqual(window.selection(), (len("First paragraph.\n\nNew"),) * 2)
        with core.connect(self.project) as db:
            window.flush_pending()
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        window.history(True)
        self.assertTrue(window.book.text.startswith("First paragraph.\n\nSecond paragraph."))
        window.history(False)
        window.history(False)
        self.assertTrue(window.book.text.startswith("First paragraph.\n\nNew\n\nSecond paragraph."))

    def test_separator_insertion_reports_saved_change_if_render_fails(self):
        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        self.position(window, window.book.blocks[0].end + 1)
        with patch.object(window, "render", side_effect=ValueError("display failed")):
            QTest.keyClicks(window.editor, "X")
        self.assertTrue(window.unsaved)
        self.assertIn("change was saved", window.status.text())
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window.reload_saved()
        self.assertFalse(window.unsaved)
        self.assertTrue(window.book.text.startswith("First paragraph.\n\nX\n\nSecond paragraph."))
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

    def test_paste_between_paragraphs_preserves_unicode_and_paragraphs(self):
        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        original = window.book
        self.position(window, window.book.blocks[0].end + 1)
        window.editor.insertPlainText("😀 First\n\nSecond")
        self.assertFalse(window.unsaved, window.status.text())
        self.assertTrue(window.book.text.startswith(
            "First paragraph.\n\n😀 First\n\nSecond\n\nSecond paragraph."
        ))
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertEqual(window.selection(), (len("First paragraph.\n\n😀 First\n\nSecond"),) * 2)
        changed = window.book
        window.history(True)
        self.assertEqual(window.book, original)
        window.history(False)
        self.assertEqual(window.book, changed)

    def test_internal_copy_paste_inserts_plain_text_without_prompt(self):
        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        self.position(window, 0, len("First"))
        copied = window.editor.createMimeDataFromSelection()
        self.assertTrue(copied.hasHtml())
        self.position(window, len("First paragraph."))
        with patch.object(QMessageBox, "question", side_effect=AssertionError("prompted")):
            window.editor.insertFromMimeData(copied)
        self.assertFalse(window.unsaved, window.status.text())
        self.assertTrue(window.book.text.startswith("First paragraph.First\n\nSecond paragraph."))
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

    def test_external_html_paste_and_drop_prompt_and_decline_keeps_text(self):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QDropEvent
        from PySide6.QtWidgets import QTextEdit

        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        original = window.book
        external = QMimeData()
        external.setText("Pasted")
        external.setHtml("<b>Pasted</b>")
        self.position(window, len("First paragraph."))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as question:
            window.editor.insertFromMimeData(external)
        question.assert_called_once()
        self.assertEqual(window.book, original)

        self.position(window, 0, len("First"))
        drop = QDropEvent(QPointF(1, 1), Qt.DropAction.MoveAction, external,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        drop.setAccepted(True)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as question, \
                patch.object(QTextEdit, "dropEvent") as qt_drop:
            window.editor.dropEvent(drop)
        question.assert_called_once()
        qt_drop.assert_not_called()
        self.assertFalse(drop.isAccepted())
        self.assertEqual(window.book, original)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

        self.position(window, len("First paragraph."))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as question:
            window.editor.insertFromMimeData(external)
        question.assert_called_once()
        self.assertTrue(window.book.text.startswith("First paragraph.Pasted\n\nSecond paragraph."))

    def test_confirmed_or_internal_drop_inserts_without_second_prompt(self):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QDropEvent

        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        window.show()
        self.position(window, 0, len("First"))
        internal = window.editor.createMimeDataFromSelection()
        point = QPointF(window.editor.cursorRect(window.editor.textCursor()).center())
        drop = QDropEvent(point, Qt.DropAction.CopyAction, internal,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        with patch.object(QMessageBox, "question", side_effect=AssertionError("prompted")):
            window.editor.dropEvent(drop)
        self.assertEqual(window.book.text.count("First"), 2, window.status.text())
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

        external = QMimeData()
        external.setText("Dropped")
        external.setHtml("<b>Dropped</b>")
        drop = QDropEvent(point, Qt.DropAction.CopyAction, external,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as question:
            window.editor.dropEvent(drop)
        question.assert_called_once()
        self.assertIn("Dropped", window.book.text)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

    def test_typing_between_protected_blocks_preserves_their_content(self):
        self.complete("First `code`.\n\nSecond `code`.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        protected = window.book.blocks[:2]
        self.assertTrue(all(block.protected for block in protected))
        self.position(window, protected[0].end + 1)
        QTest.keyClicks(window.editor, "X")
        self.assertFalse(window.unsaved, window.status.text())
        self.assertTrue(window.book.text.startswith("First `code`.\n\nX\n\nSecond `code`."))
        self.assertEqual([(block.id, block.protected) for block in (window.book.blocks[0], window.book.blocks[2])],
                         [(block.id, True) for block in protected])
        self.assertEqual(window.book.blocks[1].kind, "paragraph")
        window.history(True)
        self.assertEqual(window.book.blocks[:2], protected)

    def test_typing_between_scene_break_and_paragraph_keeps_scene(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        self.position(window, 5)
        window.change_scene()
        scene = next(block for block in window.book.blocks if block.kind == "scene_break")
        self.position(window, scene.start + 1)
        QTest.keyClicks(window.editor, "X")
        self.assertFalse(window.unsaved, window.status.text())
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertEqual(next(block for block in window.book.blocks if block.id == scene.id).kind, "scene_break")
        self.assertIn("* * *\n\nX\n\n", window.editor.toPlainText())

    def test_unicode_edit_next_to_scene_break_survives_undo_and_redo(self):
        self.complete("First 😀 paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, len("First 😀"))
        window.change_scene()
        before = window.book
        scene = next(block for block in before.blocks if block.kind == "scene_break")
        self.position(window, scene.start + 2)
        window.editor.insertPlainText("🦊")
        changed = window.book
        self.assertFalse(window.unsaved, window.status.text())
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertEqual(window.selection(), (scene.start + 3,) * 2)
        window.history(True)
        self.assertEqual(window.book, before)
        window.history(False)
        self.assertEqual(window.book, changed)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)

    def test_typing_style_is_preserved_in_new_paragraph(self):
        self.complete("First paragraph.\n\nSecond paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "unsaved", False)
        window.load_project(self.project)
        self.position(window, window.book.blocks[0].end + 1)
        with patch.object(window, "current_block", return_value=window.book.blocks[0]):
            window.toggle_style("bold")
        QTest.keyClicks(window.editor, "XY")
        self.assertFalse(window.unsaved, window.status.text())
        self.assertTrue(all(run.bold for run in window.book.runs if "X" in run.text or "Y" in run.text))
        self.assertEqual(window.editor.currentCharFormat().fontWeight(), 700)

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

    def test_backspace_joins_paragraphs_and_is_persistent_and_undoable(self):
        self.complete("First 😀 *paragraph.*\n\n**Second** paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        left, right = original.blocks[:2]
        self.position(window, right.start)
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        expected = original.text[:left.end] + " " + original.text[right.start:]
        self.assertEqual(window.book.text, expected)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertEqual(window.selection(), (left.end + 1, left.end + 1))
        self.assertEqual(len(window.book.blocks), len(original.blocks) - 1)
        self.assertTrue(any("paragraph." in run.text and run.italic for run in window.book.runs))
        self.assertTrue(any("Second" in run.text and run.bold for run in window.book.runs))
        self.assertFalse(window.unsaved)

        def display_formats():
            result = []
            for position in range(len(window.projection.text)):
                cursor = QTextCursor(window.editor.document())
                cursor.setPosition(window.projection.qt[position])
                cursor.setPosition(window.projection.qt[position + 1], QTextCursor.MoveMode.KeepAnchor)
                fmt = cursor.charFormat()
                result.append((fmt.fontWeight(), fmt.fontItalic(), fmt.fontPointSize(),
                               cursor.blockFormat().properties()))
            return result

        incremental = display_formats()
        window.render(window.selection())
        self.assertEqual(display_formats(), incremental)
        joined = window.book
        window.close()

        reopened = WholeBookWindow()
        self.addCleanup(reopened.close)
        reopened.load_project(self.project)
        self.assertEqual(reopened.book, joined)
        reopened.history(True)
        self.assertEqual(reopened.book, original)
        reopened.history(False)
        self.assertEqual(reopened.book, joined)

    def test_backspace_joins_without_adding_duplicate_whitespace(self):
        self.complete("First.\n\nSecond.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        for before_space, after_space in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(before_space=before_space, after_space=after_space):
                edited = original
                if after_space:
                    start = edited.blocks[1].start
                    edited = replace_text(edited, start, start, " ")
                if before_space:
                    end = edited.blocks[0].end
                    edited = replace_text(edited, end, end, " ")
                window.command(edited)
                self.position(window, edited.blocks[1].start)
                QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
                separator = "" if before_space or after_space else " "
                self.assertEqual(window.book.text, "First." + (" " if before_space else "") + separator
                                 + (" " if after_space else "") + "Second.\n\nAnother page.")
                window.command(original)

    def test_backspace_removes_an_empty_paragraph_without_adding_a_space(self):
        self.complete("First.\n\nSecond.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        point = original.blocks[1].start
        window.command(replace_text(original, point, point, "\n\n"))
        point = window.book.text.index("Second")
        self.position(window, point)
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        self.assertEqual(window.book.text, original.text)
        self.assertEqual(len(window.book.blocks), len(original.blocks))
        self.assertFalse(window.unsaved)

    def test_backspace_join_preserves_heading_layout(self):
        self.complete("Title\n\nBody text.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        original = window.book
        self.position(window, original.blocks[1].start)
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        QTest.qWait(20)
        self.assertEqual(window.book.blocks[0].kind, "chapter")
        self.assertTrue(window.book.text.startswith("Title Body text."))
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(window.projection.qt[window.projection.display_position(window.book.text.index("Body"))])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        self.assertEqual(cursor.charFormat().fontWeight(), 700)
        self.assertEqual(cursor.blockFormat().headingLevel(), 2)
        window.history(True)
        self.assertEqual(window.book, original)

    def test_backspace_join_preserves_active_typing_style(self):
        self.complete("First.\n\nSecond.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, window.book.blocks[1].start)
        window.toggle_style("italic")
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        QTest.keyClicks(window.editor, "X")
        self.assertTrue(window.book.text.startswith("First. XSecond."))
        self.assertTrue(next(run for run in window.book.runs if "X" in run.text).italic)
        point = window.book.text.index("X")
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(window.projection.qt[window.projection.display_position(point)])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        self.assertTrue(cursor.charFormat().fontItalic())

    def test_backspace_join_preserves_cross_page_marker(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        original = window.book
        self.position(window, original.blocks[1].start)
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        self.assertEqual(window.book.text, "First page. Second page.")
        self.assertEqual(window.book.markers[1].position, window.book.text.index("Second"))
        window.history(True)
        self.assertEqual(window.book, original)

    def test_backspace_still_deletes_selections_and_single_line_breaks(self):
        self.complete("First line second.\n\nNext paragraph.", "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        point = window.book.text.index("second")
        window.command(replace_text(window.book, point, point, "\n"))
        self.position(window, point + 1)
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        self.assertTrue(window.book.text.startswith("First line second."))
        self.position(window, 0, 5)
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        self.assertTrue(window.book.text.startswith(" line second."))

    def test_backspace_does_not_cross_protected_blocks_or_scene_breaks(self):
        self.complete("First paragraph.\n\nA `code` sample.", "Another page.")
        window = WholeBookWindow()
        def close_window():
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                window.close()
        self.addCleanup(close_window)
        window.load_project(self.project)
        protected = next(block for block in window.book.blocks if block.protected)
        self.position(window, protected.start)
        original = window.book
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        self.assertEqual(window.book, original)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertFalse(window.unsaved)
        self.assertIn("Cannot join", window.status.text())

        self.position(window, 5)
        window.change_scene()
        scene_index = next(i for i, block in enumerate(window.book.blocks) if block.kind == "scene_break")
        self.position(window, window.book.blocks[scene_index + 1].start)
        original = window.book
        QTest.keyClick(window.editor, Qt.Key.Key_Backspace)
        self.assertEqual(window.book, original)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        self.assertFalse(window.unsaved)
        self.assertIn("Cannot join", window.status.text())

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

    def test_selected_styles_update_without_replacing_the_book(self):
        self.complete("First 😀 line.\n\nSecond *italic* line.", "Last page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        self.position(window, window.book.text.index("Second"))
        window.change_kind("quote")
        window.center_block()

        def display_formats():
            result = []
            for position in range(len(window.projection.text)):
                cursor = QTextCursor(window.editor.document())
                cursor.setPosition(window.projection.qt[position])
                cursor.setPosition(window.projection.qt[position + 1], QTextCursor.MoveMode.KeepAnchor)
                fmt = cursor.charFormat()
                result.append((fmt.fontWeight(), fmt.fontItalic(), fmt.fontPointSize(),
                               cursor.blockFormat().properties()))
            return result

        for kind in ("bold", "bold", "italic"):
            self.position(window, 2, window.book.text.index("Last") - 1)
            selection = window.selection()
            with patch.object(window.editor, "setPlainText", wraps=window.editor.setPlainText) as replace_text:
                window.toggle_style(kind)
                replace_text.assert_not_called()
            self.assertEqual(window.selection(), selection)
            incremental = display_formats()
            window.render(selection)
            self.assertEqual(display_formats(), incremental)

    def test_review_only_command_does_not_replace_the_book(self):
        self.complete("A wrng sentence.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.next_issue.click()
        selection = window.selection()
        with patch.object(window.editor, "setPlainText", wraps=window.editor.setPlainText) as replace_text:
            window.reject.click()
            replace_text.assert_not_called()
        self.assertEqual(window.selection(), selection)
        self.assertEqual(next(review for review in window.book.reviews if review.kind == "spelling").status,
                         "rejected")
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        self.assertEqual(next(review for review in window.book.reviews if review.kind == "spelling").status,
                         "pending")

    def test_spelling_correction_updates_text_without_replacing_the_book(self):
        self.complete("A 😀 wrng sentence.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 0)
        window.change_kind("chapter")
        window.next_issue.click()
        original = window.book
        with patch.object(window.editor, "setPlainText", wraps=window.editor.setPlainText) as replace_text:
            window.accept.click()
            replace_text.assert_not_called()
        corrected = window.book
        self.assertIn("😀 wrong sentence", corrected.text)
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(window.projection.qt[window.projection.display_position(corrected.text.index("wrong"))])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        before = (cursor.charFormat().fontWeight(), cursor.charFormat().fontPointSize())
        window.render(window.selection())
        cursor.setPosition(window.projection.qt[window.projection.display_position(corrected.text.index("wrong"))])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        self.assertEqual((cursor.charFormat().fontWeight(), cursor.charFormat().fontPointSize()), before)
        window.history(True)
        self.assertEqual(window.book, original)
        window.history(False)
        self.assertEqual(window.book, corrected)

    def test_review_only_update_resets_temporary_typing_style(self):
        self.complete("First page.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 3)
        window.toggle_style("bold")
        window.command(set_dictionary(window.book, ["word"]))
        QTest.keyClicks(window.editor, "X")
        self.assertFalse(next(run for run in window.book.runs if "X" in run.text).bold)
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(3)
        cursor.setPosition(4, QTextCursor.MoveMode.KeepAnchor)
        self.assertEqual(cursor.charFormat().fontWeight(), 400)

    def test_text_replacement_with_changed_style_uses_full_render(self):
        self.complete("First *italic* line.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        start = window.book.text.index("italic")
        changed = replace_text(window.book, start, start + 6, "plain")
        with patch.object(window.editor, "setPlainText", wraps=window.editor.setPlainText) as replace_display:
            window.command(changed)
            replace_display.assert_called_once()
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(window.projection.qt[window.projection.display_position(start)])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        self.assertFalse(cursor.charFormat().fontItalic())

    def test_text_update_preserves_style_and_scene_projection(self):
        self.complete("First **bold** line.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.position(window, 5)
        window.change_scene()
        start = window.book.text.index("bold")
        changed = replace_text(window.book, start, start + 4, "bolder", bold=True)
        with patch.object(window.editor, "setPlainText", wraps=window.editor.setPlainText) as replace_display:
            window.command(changed)
            replace_display.assert_not_called()
        self.assertIn("* * *", window.editor.toPlainText())
        self.assertEqual(window.editor.toPlainText(), window.projection.text)
        cursor = QTextCursor(window.editor.document())
        cursor.setPosition(window.projection.qt[window.projection.display_position(start)])
        cursor.setPosition(window.projection.qt[window.projection.display_position(start + 6)],
                           QTextCursor.MoveMode.KeepAnchor)
        self.assertEqual(cursor.charFormat().fontWeight(), 700)
        window.history(True)
        self.assertIn("* * *", window.editor.toPlainText())
        self.assertIn("bold line", window.book.text)

    def test_formatting_keeps_view_near_selection(self):
        self.complete("\n\n".join(["A paragraph long enough to occupy a line."] * 100), "Another page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.resize(900, 600)
        window.show()
        window.load_project(self.project)
        self.application.processEvents()
        position = window.book.blocks[70].start + 2
        self.position(window, position, position + 5)
        window.editor.ensureCursorVisible()
        self.application.processEvents()
        before_scroll = window.editor.verticalScrollBar().value()
        self.assertGreater(before_scroll, 0)
        window.toggle_style("bold")
        self.application.processEvents()
        self.assertEqual(window.selection(), (position, position + 5))
        self.assertAlmostEqual(window.editor.verticalScrollBar().value(), before_scroll, delta=30)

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
            cursor.setPosition(window.projection.qt[window.projection.display_position(position)])
            cursor.setPosition(window.projection.qt[window.projection.display_position(position + 1)],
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
        cursor.setPosition(window.projection.qt[window.projection.display_position(window.book.blocks[-1].start)])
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

        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, window.book, window.revision, window)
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

    def test_issue_recheck_restores_saved_chapter_evidence_and_is_undoable(self):
        self.complete("CHAPTER ONE\n\nOpening.", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status, block_id) "
                       "VALUES (1, 0, 'CHAPTER ONE', 'marker', 'pending', 'pending', 'heading-1')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        self.assertEqual(window.recheck_button.text(), "Recheck issues")
        window.command(replace(window.book, reviews=tuple(
            review for review in window.book.reviews if review.kind != "chapter"
        )))
        before = window.book

        class Checker:
            def check(self, text):
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, window.book, window.revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        self.assertEqual(worker.error, "")
        window.spelling_worker = worker
        window.finish_recheck()
        chapter = next(review for review in window.book.reviews if review.kind == "chapter")
        self.assertEqual(window.book.text[chapter.start:chapter.end], "CHAPTER ONE")
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], window.book)
        window.history(True)
        self.assertEqual(window.book, before)

    def test_issue_recheck_removes_unmapped_decision_without_changing_text(self):
        self.complete("First paragraph.", "Second page.")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        decision = Review("unmapped-decision", "removal", "stale", "old header", "",
                          (), None, None, "accepted")
        window.command(replace(window.book, reviews=window.book.reviews + (decision,)))
        before = window.book

        class Checker:
            def check(self, text):
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, window.book, window.revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        window.spelling_worker = worker
        window.finish_recheck()
        self.assertFalse(any(review.id == decision.id for review in window.book.reviews))
        self.assertEqual(window.book.text, before.text)
        window.history(True)
        self.assertEqual(window.book, before)

    def test_issue_recheck_rediscovers_saved_removal_evidence(self):
        self.complete("HEAD\n\nBody text.", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                       "VALUES (1, 0, 6, 'HEAD' || char(10) || char(10), '', 'accepted')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.command(replace(window.book, reviews=tuple(
            review for review in window.book.reviews if review.kind != "removal"
        )))
        before = window.book

        class Checker:
            def check(self, text):
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, window.book, window.revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        self.assertEqual(worker.error, "")
        window.spelling_worker = worker
        window.finish_recheck()
        removal = next(review for review in window.book.reviews if review.kind == "removal")
        self.assertEqual((removal.status, removal.start, removal.end), ("accepted", 0, 0))
        self.assertEqual(window.book.text, before.text)
        window.history(True)
        self.assertEqual(window.book, before)

    def test_issue_recheck_failure_leaves_book_and_history_unchanged(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        before, revision = window.book, window.revision

        class InvalidChecker:
            def check(self, text):
                return [(0, 2, "wrong", "right")]

        @contextmanager
        def fake_server():
            yield InvalidChecker()

        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, before, revision, window)
        with patch("language_tool.language_tool", fake_server):
            worker.run()
        window.spelling_worker = worker
        window.update_controls()
        try:
            self.assertTrue(window.editor.isReadOnly())
        finally:
            window.finish_recheck()
        self.assertIn("recheck failed", window.status.text())
        self.assertFalse(window.editor.isReadOnly())
        self.assertTrue(window.recheck_button.isEnabled())
        self.assertEqual((window.book, window.revision), (before, revision))
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db), (before, revision))

    def test_issue_recheck_reports_invalid_saved_ocr_evidence(self):
        self.complete("HEAD\n\nBody text.", "Second page.")
        with core.connect(self.project) as db:
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                       "VALUES (1, 0, 6, 'HEAD' || char(10) || char(10), '', 'accepted')")
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        before, revision = window.book, window.revision
        with core.connect(self.project) as db:
            db.execute("UPDATE suggestions SET original = 'invalid' WHERE page_number = 1")
        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, before, revision, window)
        with patch("language_tool.language_tool") as checker:
            worker.run()
        checker.assert_not_called()
        self.assertIn("invalid source evidence", worker.error)
        window.spelling_worker = worker
        window.finish_recheck()
        self.assertIn("recheck failed", window.status.text())
        self.assertEqual((window.book, window.revision), (before, revision))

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

        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, window.book, window.revision, window)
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

    def test_recheck_locks_edits_and_review_actions_until_complete(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        window.show()
        self.position(window, 0)
        QTest.keyClicks(window.editor, "X")
        started, release = Event(), Event()

        class Checker:
            def check(self, text):
                started.set()
                if not release.wait(10):
                    raise ValueError("Timed out waiting for the test.")
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        with patch("language_tool.language_tool", fake_server):
            window.start_recheck()
            worker = window.spelling_worker
            self.assertIsNotNone(worker)
            try:
                self.assertTrue(started.wait(5))
                before, revision = window.book, window.revision
                self.assertIsNone(window.pending_base)
                self.assertTrue(window.editor.isReadOnly())
                for button in (window.undo_button, window.redo_button, window.bold_button,
                               window.chapter_button, window.scene_button, window.dictionary_button,
                               window.accept, window.reject, window.correction, window.mark_correct):
                    self.assertFalse(button.isEnabled(), button.text())
                self.assertTrue(window.next_issue.isEnabled())
                window.editor.setFocus()
                QTest.keyClicks(window.editor, "Edit")
                QTest.keyClick(window.editor, Qt.Key.Key_Return)
                QTest.keyClick(window.editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                QTest.keyClick(window.editor, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
                mime = QMimeData()
                mime.setText("Paste")
                window.editor.insertFromMimeData(mime)
                window.history(True)
                window.toggle_style("bold")
                with self.assertRaisesRegex(ValueError, "issue recheck"):
                    window.command(replace_text(before, 0, 0, "Other "))
                with self.assertRaisesRegex(ValueError, "issue recheck"):
                    window.load_project(self.project)
                window.next_issue.click()
                self.assertIsNotNone(window.current_issue())
                self.assertFalse(window.accept.isEnabled())
                self.assertFalse(window.reject.isEnabled())
                window.issues.setFocus()
                QTest.keyClick(window.issues, Qt.Key.Key_A)
                QTest.keyClick(window.issues, Qt.Key.Key_R)
                self.assertEqual((window.book, window.revision), (before, revision))
                self.assertEqual(window.editor.toPlainText(), window.projection.text)
            finally:
                release.set()
                worker.wait(10000)
                self.application.processEvents()
        self.assertIsNone(window.spelling_worker)
        self.assertFalse(window.editor.isReadOnly())
        self.assertTrue(window.bold_button.isEnabled())
        self.assertIn("recheck complete", window.status.text())
        self.assertFalse(any(review.kind == "spelling" for review in window.book.reviews))
        window.history(True)
        self.assertEqual(window.book, before)
        self.position(window, 0)
        QTest.keyClicks(window.editor, "Y")
        self.assertTrue(window.book.text.startswith("YX"))

    def test_recheck_external_change_reports_conflict_and_unlocks(self):
        self.complete()
        window = WholeBookWindow()
        self.addCleanup(window.close)
        window.load_project(self.project)
        started, release = Event(), Event()

        class Checker:
            def check(self, text):
                started.set()
                if not release.wait(10):
                    raise ValueError("Timed out waiting for the test.")
                return []

        @contextmanager
        def fake_server():
            yield Checker()

        with patch("language_tool.language_tool", fake_server):
            window.start_recheck()
            worker = window.spelling_worker
            self.assertIsNotNone(worker)
            try:
                self.assertTrue(started.wait(5))
                before, revision = window.book, window.revision
                external = replace_text(before, 0, 0, "Outside ")
                with core.connect(self.project) as db:
                    db.execute("BEGIN IMMEDIATE")
                    save_document(db, revision, external, expected_book=before)
            finally:
                release.set()
                worker.wait(10000)
                self.application.processEvents()
        self.assertIsNone(window.spelling_worker)
        self.assertFalse(window.editor.isReadOnly())
        self.assertTrue(window.recheck_button.isEnabled())
        self.assertIn("recheck could not be saved", window.status.text())
        self.assertEqual((window.book, window.revision), (before, revision))
        with core.connect(self.project) as db:
            self.assertEqual(load_document(db)[0], external)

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
        from whole_book_ui import _ReviewThread
        worker = _ReviewThread(self.project, window.book, window.revision, window)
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
