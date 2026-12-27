import json
import os
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QPoint, QProcess, Qt
from PySide6.QtGui import QTextCursor, QTextFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QSplitter
from PIL import Image
from spellchecker import SpellChecker

import app
import core
from project_files import read_project_file
from marker_backend import furniture_ranges


class Checker:
    def unknown(self, words):
        return set(words) & {"quik"}

    def correction(self, word):
        return "quick"


class ReviewWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-project-files-")
        self.addCleanup(temporary.cleanup)
        self.project_files = Path(temporary.name) / "projects"
        projects = patch.object(app, "PROJECTS", self.project_files)
        projects.start()
        self.addCleanup(projects.stop)

    def test_import_prompts_for_name_and_reopens_named_project(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            workspaces = Path(directory) / "workspaces"
            with patch.object(core, "WORKSPACES", workspaces):
                window = app.Window()
                with patch.object(app.QFileDialog, "getOpenFileName", return_value=(str(fixture), "")), \
                     patch.object(app.Preflight, "exec", return_value=QDialog.DialogCode.Accepted), \
                     patch.object(app.QInputDialog, "getText", return_value=("My Book", True)) as prompt:
                    window.import_file()
                self.assertEqual(prompt.call_args.kwargs["text"], "galaxy-sample")
                project = window.project
                self.assertIsNotNone(project)
                self.assertTrue(project.name.startswith("My Book-"))
                self.assertEqual(window.windowTitle(), "ScanConverter - My Book")
                project_file = self.project_files / "My Book.scanproject"
                self.assertEqual(read_project_file(project_file), project.resolve())
                window.close()
                reopened = app.Window()
                with patch.object(app.QFileDialog, "getOpenFileName",
                                  return_value=(str(project_file), "")) as dialog:
                    reopened.open_project()
                self.assertEqual(dialog.call_args.args[2], str(self.project_files))
                self.assertEqual(dialog.call_args.args[3], "ScanConverter projects (*.scanproject)")
                self.assertEqual(reopened.project, project.resolve())
                self.assertEqual(reopened.windowTitle(), "ScanConverter - My Book")
                reopened.close()

    def test_canceling_project_name_does_not_create_workspace(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            workspaces = Path(directory) / "workspaces"
            with patch.object(core, "WORKSPACES", workspaces):
                window = app.Window()
                with patch.object(app.QFileDialog, "getOpenFileName", return_value=(str(fixture), "")), \
                     patch.object(app.Preflight, "exec", return_value=QDialog.DialogCode.Accepted), \
                     patch.object(app.QInputDialog, "getText", return_value=("", False)):
                    window.import_file()
                self.assertIsNone(window.project)
                self.assertFalse(workspaces.exists())
                self.assertFalse(self.project_files.exists())
                window.close()

    def test_page_boundary_controls_apply_from_either_page_and_survive_reopening(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                results = iter([core.OcrResult("First.", "one"), core.OcrResult("Second.", "two")])
                for number in (1, 2):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: next(results)))
                window = app.Window()
                window.load_project(project)
                self.assertFalse(window.previous_boundary.isEnabled())
                self.assertTrue(window.next_boundary.isEnabled())
                window.next_boundary.setCurrentIndex(window.next_boundary.findData("continue"))
                window.next_boundary.activated.emit(window.next_boundary.currentIndex())
                self.assertEqual(core.preview_book(project)[0], "First. Second.")
                chapter = core.add_chapter(project, 2, 0, "Opening")
                window.refresh_chapters()
                self.assertIn("chapter boundary", window.boundary_status.text())
                core.set_chapter_decision(project, chapter, "rejected")
                window.refresh_chapters()
                self.assertEqual(window.boundary_status.text(), "")
                window.pages.setCurrentRow(1)
                self.assertEqual(window.previous_boundary.currentData(), "continue")
                self.assertFalse(window.next_boundary.isEnabled())
                window.previous_boundary.setCurrentIndex(window.previous_boundary.findData("separate"))
                window.previous_boundary.activated.emit(window.previous_boundary.currentIndex())
                self.assertEqual(core.preview_book(project)[0], "First.\n\nSecond.")
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.next_boundary.currentData(), "separate")
                reopened.next_boundary.setCurrentIndex(reopened.next_boundary.findData("auto"))
                reopened.next_boundary.activated.emit(reopened.next_boundary.currentIndex())
                self.assertEqual(reopened.next_boundary.currentData(), "auto")
                reopened.close()

    def test_page_boundary_control_reports_blocked_and_changed_choices(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                results = iter([core.OcrResult("Broken-", "one"), core.OcrResult("word.", "two")])
                for number in (1, 2):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: next(results)))
                window = app.Window()
                window.load_project(project)
                with patch.object(window, "error") as error:
                    window.next_boundary.setCurrentIndex(window.next_boundary.findData("continue"))
                    window.next_boundary.activated.emit(window.next_boundary.currentIndex())
                self.assertIn("word join", str(error.call_args.args[1]))
                self.assertEqual(window.next_boundary.currentData(), "auto")
                core.set_join_decision(project, 1, "rejected")
                window.next_boundary.setCurrentIndex(window.next_boundary.findData("continue"))
                window.next_boundary.activated.emit(window.next_boundary.currentIndex())
                core.save_page_edit(project, 2, "word.", "words.")
                window.refresh_pages(1)
                self.assertIn("boundary changed", window.boundary_status.text())
                self.assertEqual(window.next_boundary.currentData(), "continue")
                window.close()

    def test_automatic_boundary_labels_match_assembly_and_update_with_decisions(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                results = iter([core.OcrResult("He was", "one"), core.OcrResult("walking.", "two")])
                for number in (1, 2):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: next(results)))
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.next_boundary.currentText(), "Automatic: continue paragraph")
                self.assertEqual(core.preview_book(project)[0], "He was walking.")
                window.pages.setCurrentRow(1)
                self.assertEqual(window.previous_boundary.currentText(), "Automatic: continue paragraph")
                chapter = core.add_chapter(project, 2, 0, "Opening")
                window.refresh_chapters()
                self.assertEqual(window.previous_boundary.currentText(), "Automatic: start new paragraph")
                self.assertIn("He was\n\n# Opening", core.preview_book(project)[0])
                core.set_chapter_decision(project, chapter, "rejected")
                window.refresh_chapters()
                self.assertEqual(window.previous_boundary.currentText(), "Automatic: continue paragraph")
                core.save_page_edit(project, 1, "He was", "He stopped.")
                window.refresh_pages(2)
                self.assertEqual(window.previous_boundary.currentText(), "Automatic: start new paragraph")
                self.assertEqual(core.preview_book(project)[0], "He stopped.\n\nwalking.")
                window.close()

    def test_detected_indent_is_visible_on_both_sides_of_the_boundary(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                layout = {"scanconverter_first_line_indent": {"block_id": "first"},
                          "children": [{"children": [
                              {"id": "first", "block_type": "Text", "html": "<p>walking.</p>"}
                          ]}]}
                results = iter([core.OcrResult("He was", "one"),
                                core.OcrResult("walking.", "two", layout=json.dumps(layout))])
                for number in (1, 2):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: next(results)))
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.next_boundary.currentText(), "Automatic: start new paragraph")
                self.assertIn("possible paragraph indent", window.boundary_status.text())
                window.pages.setCurrentRow(1)
                self.assertEqual(window.previous_boundary.currentText(), "Automatic: start new paragraph")
                self.assertIn("possible paragraph indent", window.boundary_status.text())
                window.previous_boundary.setCurrentIndex(window.previous_boundary.findData("continue"))
                window.previous_boundary.activated.emit(window.previous_boundary.currentIndex())
                self.assertEqual(core.preview_book(project)[0], "He was walking.")
                self.assertIn("possible paragraph indent", window.boundary_status.text())
                window.close()

    def test_automatic_boundary_label_distinguishes_word_join_and_review(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                results = iter([core.OcrResult("Broken-", "one"), core.OcrResult("word.", "two")])
                for number in (1, 2):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: next(results)))
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.next_boundary.currentText(), "Automatic: start new paragraph")
                self.assertIn("word join needs review", window.next_boundary.toolTip())
                core.set_join_decision(project, 1, "accepted")
                window.refresh_pages(1)
                self.assertEqual(window.next_boundary.currentText(), "Automatic: join word")
                self.assertEqual(core.preview_book(project)[0], "Brokenword.")
                core.save_page_edit(project, 2, "word.", "words.")
                window.refresh_pages(1)
                self.assertEqual(window.next_boundary.currentText(), "Automatic: start new paragraph")
                self.assertIn("boundary changed", window.next_boundary.toolTip())
                self.assertEqual(core.preview_book(project)[0], "Broken-\n\nwords.")
                core.set_join_decision(project, 1, "rejected")
                window.refresh_pages(1)
                self.assertEqual(window.next_boundary.currentText(), "Automatic: start new paragraph")
                self.assertEqual(core.preview_book(project)[0], "Broken-\n\nwords.")
                window.close()

    def test_open_project_cancel_and_invalid_file_preserve_current_project(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory) / "workspaces"):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 1)
                window = app.Window()
                window.load_project(project)
                with patch.object(app.QFileDialog, "getOpenFileName", return_value=("", "")), \
                     patch.object(window, "error") as error:
                    window.open_project()
                error.assert_not_called()
                broken = self.project_files / "Broken.scanproject"
                broken.write_text('{"version": 1, "database": "missing/project.sqlite3"}', encoding="utf-8")
                with patch.object(app.QFileDialog, "getOpenFileName", return_value=(str(broken), "")), \
                     patch.object(window, "error") as error:
                    window.open_project()
                self.assertIn("database is missing", str(error.call_args.args[1]))
                self.assertEqual(window.project, project)
                self.assertFalse((self.project_files / "missing").exists())
                window.close()

    def test_failed_project_file_creation_reports_saved_workspace(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory) / "workspaces"):
                window = app.Window()
                with patch.object(app.Preflight, "exec", return_value=QDialog.DialogCode.Accepted), \
                     patch.object(app.QInputDialog, "getText", return_value=("Book", True)), \
                     patch.object(app, "create_project_file", side_effect=OSError("locked")), \
                     patch.object(window, "error") as error:
                    window.import_source(fixture)
                saved = next(core.WORKSPACES.iterdir())
                self.assertTrue((saved / "project.sqlite3").is_file())
                self.assertIn(str(saved), str(error.call_args.args[1]))
                self.assertIn("project file could not be saved: locked", str(error.call_args.args[1]))
                self.assertIsNone(window.project)
                window.close()

    def test_project_opens_for_review_when_generated_markdown_cannot_be_written(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("Body.", "raw")))
                window = app.Window()
                with patch.object(app, "save_book_markdown", side_effect=OSError("Markdown is locked")), \
                     patch.object(window, "error") as error:
                    window.load_project(project)
                self.assertEqual(window.project, project)
                self.assertEqual(window.text.toPlainText(), "Body.")
                self.assertTrue(window.edit_page_button.isEnabled())
                self.assertIn("Markdown is locked", str(error.call_args.args[1]))
                window.close()

    def test_legacy_overlapping_chapters_can_be_opened_and_repaired_but_not_exported(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("Chapter One\n\nBody.", "raw")))
                core.add_chapter(project, 1, 0, "Chapter One")
                with core.connect(project) as db:
                    invalid = db.execute(
                        "INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status) "
                        "VALUES (1, 8, 'Midpoint', 'manual', 'accepted', 'accepted')"
                    ).lastrowid
                window = app.Window()
                with patch.object(window, "error") as error:
                    window.load_project(project)
                self.assertEqual(window.project, project)
                self.assertEqual(window.chapters.count(), 2)
                self.assertIn("overlap", str(error.call_args.args[1]))
                with patch.object(window, "error") as error, \
                     patch.object(app.QFileDialog, "getSaveFileName") as dialog:
                    window.export_document("md")
                self.assertIn("overlap", str(error.call_args.args[1]))
                dialog.assert_not_called()
                row = next(i for i in range(window.chapters.count())
                           if window.chapters.item(i).data(Qt.ItemDataRole.UserRole) == invalid)
                window.chapters.setCurrentRow(row)
                window.remove_chapter_action.trigger()
                self.assertEqual(window.chapters.count(), 1)
                self.assertEqual((project / "book.md").read_text(encoding="utf-8"),
                                 "# Chapter One\n\nBody.\n")
                window.close()
                reopened = app.Window()
                with patch.object(reopened, "error") as error:
                    reopened.load_project(project)
                error.assert_not_called()
                reopened.close()

    def test_import_pdf_zip_and_image_folder_process_and_reopen(self):
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            root = Path(directory)
            workspaces = root / "workspaces"
            folder = root / "Scans.edition"
            folder.mkdir()
            for name in ("page1.png", "page2.png"):
                Image.new("RGB", (20, 30), "white").save(folder / name)
            archive = root / "Book.zip"
            with zipfile.ZipFile(archive, "w") as output:
                for image in folder.iterdir():
                    output.write(image, image.name)
            pdf = root / "Book.pdf"
            document = core.pdfium.PdfDocument.new()
            try:
                for _ in range(2):
                    page = document.new_page(144, 72)
                    page.close()
                document.save(str(pdf))
            finally:
                document.close()

            def accept_range(dialog):
                dialog.first.setValue(2)
                dialog.last.setValue(2)
                return QDialog.DialogCode.Accepted

            with patch.object(core, "WORKSPACES", workspaces):
                for source in (folder, archive, pdf):
                    with self.subTest(source=source.name):
                        window = app.Window()
                        with patch.object(app.QFileDialog, "getOpenFileName", return_value=(str(source), "")), \
                             patch.object(app.QFileDialog, "getExistingDirectory", return_value=str(source)), \
                             patch.object(app.Preflight, "exec", accept_range), \
                             patch.object(app.QInputDialog, "getText", return_value=(source.name, True)) as prompt:
                            if source.is_dir():
                                window.import_folder_action.trigger()
                            else:
                                window.import_file_action.trigger()
                        self.assertEqual(prompt.call_args.kwargs["text"],
                                         source.name if source.is_dir() else source.stem)
                        project = window.project
                        self.assertIsNotNone(project)
                        self.assertEqual(window.pages.count(), 1)
                        self.assertEqual(window.pages.currentItem().data(Qt.ItemDataRole.UserRole), 2)
                        self.assertFalse(window.image.pixmap().isNull())
                        if source.is_dir():
                            for image in source.iterdir():
                                image.unlink()
                            source.rmdir()
                        else:
                            source.unlink()
                        core.process_page(project, 2, Checker(), types.SimpleNamespace(
                            recognize=lambda *args: core.OcrResult("the quik fox", "raw")))
                        window.refresh_pages()
                        window.suggestions.setCurrentRow(0)
                        window.accept_button.click()
                        self.assertEqual(window.text.toPlainText(), "the quick fox")
                        window.close()
                        reopened = app.Window()
                        project_file = next(path for path in self.project_files.iterdir()
                                            if read_project_file(path) == project.resolve())
                        with patch.object(app.QFileDialog, "getOpenFileName",
                                          return_value=(str(project_file), "")):
                            reopened.open_project()
                        self.assertEqual(reopened.text.toPlainText(), "the quick fox")
                        self.assertFalse(reopened.image.pixmap().isNull())
                        reopened.close()

    def test_canceling_folder_import_and_invalid_pdf_are_reported_safely(self):
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            root = Path(directory)
            with patch.object(core, "WORKSPACES", root / "workspaces"):
                window = app.Window()
                with patch.object(app.QFileDialog, "getExistingDirectory", return_value=""), \
                     patch.object(app.Preflight, "exec") as preflight:
                    window.import_folder_action.trigger()
                preflight.assert_not_called()
                source = root / "damaged.pdf"
                source.write_bytes(b"not a pdf")
                with patch.object(app.QFileDialog, "getOpenFileName", return_value=(str(source), "")), \
                     patch.object(window, "error") as error:
                    window.import_file_action.trigger()
                error.assert_called_once()
                self.assertIn("Cannot read PDF", str(error.call_args.args[1]))
                self.assertIsNone(window.project)
                self.assertFalse((root / "workspaces").exists())
                window.close()

    def test_pdf_derived_cbz_review_and_reopen(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        self.assertTrue(fixture.is_file(), "The project-local PDF-derived test CBZ is missing.")
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                inventory = core.inspect_archive(fixture)
                self.assertEqual(len(inventory.pages), 6)
                project = core.create_project(fixture, inventory, 1, 2)
                manager = types.SimpleNamespace(recognize=lambda *args:
                    core.OcrResult(markdown="the quik fox", raw="original result"))
                core.process_page(project, 1, Checker(), manager)
                window = app.Window()
                window.load_project(project)
                self.assertFalse(window.image.pixmap().isNull())
                self.assertEqual(window.text.toPlainText(), "the quik fox")
                self.assertEqual(window.suggestions.count(), 1)
                window.suggestions.setCurrentRow(0)
                window.accept_button.click()
                self.assertEqual(window.text.toPlainText(), "the quick fox")
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.text.toPlainText(), "the quick fox")
                reopened.suggestions.setCurrentRow(0)
                reopened.reject_button.click()
                self.assertEqual(reopened.text.toPlainText(), "the quik fox")
                reopened.pages.setCurrentRow(1)
                self.assertIn("pending", reopened.text.toPlainText())
                reopened.close()

    def test_inline_actions_apply_to_clicked_suggestion_and_chapter(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                texts = ["quik and quik", "Chapter one\n\nBody"]
                for number, text in enumerate(texts, 1):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: core.OcrResult(text, "raw")))
                chapter = core.add_chapter(project, 2, 0, "Chapter one")
                with core.connect(project) as db:
                    db.execute("UPDATE chapters SET status = 'pending' WHERE id = ?", (chapter,))
                window = app.Window()
                window.load_project(project)
                window.show()
                window.activateWindow()
                self.application.processEvents()
                window.suggestions.setCurrentRow(0)
                second = window.suggestions.item(1)
                row = window.suggestions.itemWidget(second)
                QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
                self.assertEqual(window.suggestions.currentRow(), 1)
                window.suggestions.setCurrentRow(0)
                button = window.suggestions.itemWidget(second).findChild(QPushButton, "inlineAccept")
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                with core.connect(project) as db:
                    self.assertEqual([row["status"] for row in db.execute(
                        "SELECT status FROM suggestions ORDER BY start")], ["pending", "accepted"])
                self.assertEqual(window.text.toPlainText(), "quik and quick")
                window.tabs.setCurrentIndex(1)
                chapter_item = window.chapters.item(0)
                window.chapters.itemWidget(chapter_item).findChild(QPushButton, "inlineReject").click()
                with core.connect(project) as db:
                    self.assertEqual(db.execute("SELECT status FROM chapters WHERE id = ?", (chapter,)).fetchone()[0],
                                     "rejected")
                self.assertEqual(window.pages.currentRow(), 1)
                window.close()

    def test_review_shortcuts_advance_only_pending_and_do_not_intercept_page_edits(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                for number, text in enumerate(("wouldn't quik quik", "quik"), 1):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: core.OcrResult(text, "raw")))
                with core.connect(project) as db:
                    db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                               "VALUES (1, 0, 6, 'wouldn', 'would', 'accepted')")
                window = app.Window()
                window.load_project(project)
                window.show()
                window.activateWindow()
                window.suggestions.setFocus()
                self.application.processEvents()
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertIn("quik -> quick", window.suggestions.currentItem().text())
                first = window.suggestions.currentItem().data(Qt.ItemDataRole.UserRole)
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertNotEqual(window.suggestions.currentItem().data(Qt.ItemDataRole.UserRole), first)
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertEqual(window.pages.currentRow(), 1)
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertEqual(window.pages.currentRow(), 0)
                self.assertEqual(window.suggestions.currentItem().data(Qt.ItemDataRole.UserRole), first)
                QTest.keyClick(window.suggestions, Qt.Key.Key_A)
                self.assertEqual(window.text.toPlainText(), "would't quick quik")
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                QTest.keyClick(window.suggestions, Qt.Key.Key_R)
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertEqual(window.pages.currentRow(), 1)
                self.assertIn("quik -> quick", window.suggestions.currentItem().text())
                QTest.keyClick(window.suggestions, Qt.Key.Key_R)
                with core.connect(project) as db:
                    self.assertEqual(db.execute(
                        "SELECT status FROM suggestions WHERE page_number=2").fetchone()[0], "rejected")
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertEqual(window.pages.currentRow(), 1)
                window.begin_page_edit()
                window.text.moveCursor(QTextCursor.MoveOperation.Start)
                QTest.keyClick(window.text, Qt.Key.Key_A)
                self.assertTrue(window.text.toPlainText().startswith("a"))
                with core.connect(project) as db:
                    self.assertEqual(db.execute(
                        "SELECT status FROM suggestions WHERE page_number=2").fetchone()[0], "rejected")
                window.cancel_page_edit()
                window.close()

    def test_chapter_shortcuts_skip_resolved_issues_and_act_on_selected_chapter(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                for number, text in enumerate(("First\n\nBody", "Second\n\nBody"), 1):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: core.OcrResult(text, "raw")))
                with core.connect(project) as db:
                    for page, offset, title, status in (
                        (1, None, "Stale", "accepted"),
                        (1, 0, "First", "pending"),
                        (2, 0, "Second", "pending"),
                    ):
                        db.execute(
                            "INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status) "
                            "VALUES (?, ?, ?, 'marker', ?, ?)", (page, offset, title, status, status))
                window = app.Window()
                window.load_project(project)
                window.show()
                window.activateWindow()
                window.tabs.setCurrentIndex(1)
                window.chapters.setCurrentRow(1)
                window.chapters.setFocus()
                self.application.processEvents()
                QTest.keyClick(window.chapters, Qt.Key.Key_Space)
                self.assertIn("Second", window.chapters.currentItem().text())
                QTest.keyClick(window.chapters, Qt.Key.Key_R)
                with core.connect(project) as db:
                    self.assertEqual(db.execute(
                        "SELECT status FROM chapters WHERE title='Second'").fetchone()[0], "rejected")
                QTest.keyClick(window.chapters, Qt.Key.Key_Space)
                self.assertIn("First", window.chapters.currentItem().text())
                QTest.keyClick(window.chapters, Qt.Key.Key_A)
                with core.connect(project) as db:
                    self.assertEqual(db.execute(
                        "SELECT status FROM chapters WHERE title='First'").fetchone()[0], "accepted")
                QTest.keyClick(window.chapters, Qt.Key.Key_Space)
                self.assertIn("First", window.chapters.currentItem().text())
                window.close()

    def test_space_advances_from_a_join_shown_on_the_next_page(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 2)
                for number, text in enumerate(("a broken-", "word then quik"), 1):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: core.OcrResult(text, "raw")))
                window = app.Window()
                window.load_project(project)
                window.show()
                window.activateWindow()
                window.pages.setCurrentRow(1)
                join_row = next(index for index in range(window.suggestions.count())
                                if window.suggestions.item(index).data(Qt.ItemDataRole.UserRole + 2) == "join")
                window.suggestions.setCurrentRow(join_row)
                window.suggestions.setFocus()
                self.application.processEvents()
                QTest.keyClick(window.suggestions, Qt.Key.Key_Space)
                self.assertIn("quik -> quick", window.suggestions.currentItem().text())
                self.assertEqual(window.pages.currentRow(), 1)
                window.close()

    def test_old_partial_apostrophe_suggestions_are_marked_stale(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                text = "wouldn't shouldn\u2019t"
                with core.connect(project) as db:
                    db.execute("UPDATE pages SET status = 'complete', raw_text = ?", (text,))
                    for original, replacement, status in (
                            ("wouldn", "would", "pending"), ("shouldn", "should", "accepted")):
                        start = text.index(original)
                        db.execute(
                            "INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                            "VALUES (1, ?, ?, ?, ?, ?)",
                            (start, start + len(original), original, replacement, status),
                        )
                window = app.Window()
                window.load_project(project)
                self.assertIn("2 suggestions awaiting review", window.status.text())
                self.assertIn("stale: partial apostrophe word", window.suggestions.item(0).text())
                self.assertIn("stale: partial apostrophe word", window.suggestions.item(1).text())
                window.suggestions.setCurrentRow(0)
                with patch.object(window, "error") as error, patch.object(app.QInputDialog, "getText") as prompt:
                    window.correct_button.click()
                error.assert_called_once()
                prompt.assert_not_called()
                with patch.object(window, "error") as error:
                    window.accept_button.click()
                error.assert_called_once()
                self.assertIn("apostrophe", str(error.call_args.args[1]))
                window.suggestions.setCurrentRow(1)
                window.reject_button.click()
                self.assertEqual(window.text.toPlainText(), text)
                window.suggestions.setCurrentRow(0)
                window.reject_button.click()
                self.assertIn("0 suggestions awaiting review", window.status.text())
                window.close()

    def test_manual_spelling_correction_reopens_and_undoes(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("the quik fox", "raw")))
                window = app.Window()
                window.load_project(project)
                window.suggestions.setCurrentRow(0)
                with patch.object(app.QInputDialog, "getText", return_value=("ignored", False)):
                    window.correct_button.click()
                self.assertEqual(window.text.toPlainText(), "the quik fox")
                with patch.object(app.QInputDialog, "getText", return_value=("quirk", True)) as prompt:
                    window.correct_button.click()
                self.assertEqual(prompt.call_args.kwargs["text"], "quick")
                self.assertEqual(window.text.toPlainText(), "the quirk fox")
                self.assertIn("manual; suggested: quick", window.suggestions.item(0).text())
                self.assertEqual(core.preview_book(project)[0], "the quirk fox")
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.text.toPlainText(), "the quirk fox")
                reopened.suggestions.setCurrentRow(0)
                with patch.object(reopened, "error") as error, \
                     patch.object(app.QInputDialog, "getText", return_value=("", True)):
                    reopened.correct_button.click()
                error.assert_called_once()
                self.assertEqual(reopened.text.toPlainText(), "the quirk fox")
                reopened.reject_button.click()
                self.assertEqual(reopened.text.toPlainText(), "the quik fox")
                reopened.reset_button.click()
                self.assertIn("quik -> quick", reopened.suggestions.item(0).text())
                self.assertNotIn("manual;", reopened.suggestions.item(0).text())
                reopened.accept_button.click()
                self.assertEqual(reopened.text.toPlainText(), "the quick fox")
                reopened.close()

    def test_automatic_removal_can_be_restored_and_reset(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                full, clean = "HEADER\n\nthe quik fox", "the quik fox"
                manager = types.SimpleNamespace(recognize=lambda *args:
                    core.OcrResult(full, "raw", furniture_ranges(full, clean)))
                core.process_page(project, 1, Checker(), manager)
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.text.toPlainText(), clean)
                window.suggestions.setCurrentRow(0)
                with patch.object(window, "error") as error:
                    window.correct_button.click()
                error.assert_called_once()
                window.reject_button.click()
                self.assertEqual(window.text.toPlainText(), full)
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.text.toPlainText(), full)
                reopened.suggestions.setCurrentRow(0)
                reopened.reset_button.click()
                self.assertEqual(reopened.text.toPlainText(), clean)
                reopened.close()

    def test_page_boundary_decision_updates_preview_and_survives_reopen(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 2)
                results = iter([core.OcrResult("The promulga-", "one"),
                                core.OcrResult("tion continued.", "two")])
                manager = types.SimpleNamespace(recognize=lambda *args: next(results))
                checker = SpellChecker()
                core.process_page(project, 1, checker, manager)
                core.process_page(project, 2, checker, manager)
                window = app.Window()
                window.load_project(project)
                join_row = next(
                    i for i in range(window.suggestions.count())
                    if window.suggestions.item(i).data(Qt.ItemDataRole.UserRole + 2) == "join"
                )
                window.suggestions.setCurrentRow(join_row)
                window.reject_button.click()
                self.assertEqual(core.preview_book(project)[0], "The promulga-\n\ntion continued.")
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                reopened.suggestions.setCurrentRow(join_row)
                reopened.reset_button.click()
                self.assertEqual(core.preview_book(project)[0], "The promulgation continued.")
                with patch.object(app.QDialog, "exec") as dialog:
                    reopened.tabs.setCurrentIndex(2)
                dialog.assert_not_called()
                self.assertEqual(reopened.preview_text.toPlainText(), "The promulgation continued.")
                reopened.close()

    def test_export_warns_for_unresolved_review_and_saves_md_through_the_menu(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 1)
                window = app.Window()
                self.assertFalse(window.export_button.isEnabled())
                window.load_project(project)
                self.assertFalse(window.export_button.isEnabled())
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("the quik fox", "raw")))
                window.refresh_pages()
                self.assertTrue(window.export_button.isEnabled())
                destination = project / "Reviewed"
                with patch.object(app.QMessageBox, "exec", return_value=app.QMessageBox.StandardButton.No), \
                     patch.object(app.QFileDialog, "getSaveFileName") as dialog:
                    window.export_button.menu().actions()[0].trigger()
                dialog.assert_not_called()
                with patch.object(app.QMessageBox, "exec", return_value=app.QMessageBox.StandardButton.Yes), \
                     patch.object(app.QFileDialog, "getSaveFileName", return_value=(str(destination), "")):
                    window.export_button.menu().actions()[0].trigger()
                self.assertEqual(destination.with_suffix(".md").read_bytes(), (project / "book.md").read_bytes())
                self.assertIn("Exported MD", window.status.text())
                window.begin_page_edit()
                self.assertFalse(window.export_button.isEnabled())
                window.cancel_page_edit()
                self.assertTrue(window.export_button.isEnabled())
                window.worker = QProcess(window)
                window.update_buttons()
                self.assertFalse(window.export_button.isEnabled())
                window.worker = None
                window.close()
                (project / "book.md").unlink()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual((project / "book.md").read_text(encoding="utf-8"), "the quik fox\n")
                reopened.close()

    def test_export_cancel_and_background_conversion_errors_do_not_report_success(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_source(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("Text", "raw")))
                window = app.Window()
                window.load_project(project)
                with patch.object(app.QFileDialog, "getSaveFileName", return_value=("", "")), \
                     patch.object(app, "export_book") as export:
                    window.export_document("docx")
                export.assert_not_called()
                destination = project / "test.docx"
                with patch.object(app.QFileDialog, "getSaveFileName", return_value=(str(destination), "")), \
                     patch.object(app, "export_book", side_effect=ValueError("conversion failed")), \
                     patch.object(app.QMessageBox, "critical") as error:
                    window.export_document("docx")
                self.assertIn("conversion failed", error.call_args.args[2])
                self.assertNotIn("Exported", window.status.text())
                self.assertFalse(destination.exists())
                window.close()

    def test_export_defaults_to_the_saved_project_name_for_each_format(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                for name, basename in (("My Book", "My Book"),
                                       ("A Book: Volume 1?", "A Book_ Volume 1_"),
                                       ("CON", "_CON"),
                                       ("A long project name " * 4, ("A long project name " * 4).strip())):
                    with self.subTest(name=name):
                        project = core.create_project(fixture, core.inspect_source(fixture), 1, 1, name)
                        core.process_page(project, 1, Checker(), types.SimpleNamespace(
                            recognize=lambda *args: core.OcrResult("Text", "raw")))
                        window = app.Window()
                        window.load_project(project)
                        for format in ("md", "docx", "odt"):
                            with self.subTest(format=format), \
                                 patch.object(app.QFileDialog, "getSaveFileName", return_value=("", "")) as dialog:
                                window.export_document(format)
                            self.assertEqual(Path(dialog.call_args.args[2]),
                                             project / "exports" / f"{basename}.{format}")
                        self.assertEqual((project / "book.md").read_text(encoding="utf-8"), "Text\n")
                        window.close()

    def test_existing_capitalized_boundary_becomes_a_review_issue(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 3)
                with core.connect(project) as db:
                    for number, text in enumerate(("Before Dur-", "ing and Cap-", "ital after."), 1):
                        db.execute("UPDATE pages SET status = 'complete', raw_text = ? WHERE number = ?",
                                   (text, number))
                    db.execute("INSERT INTO page_joins VALUES (2, 3, 'Cap', 'ital', 'rejected', 'pending')")
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.tabs.tabText(0), "Review text (1)")
                window.pages.setCurrentRow(2)
                window.next_issue_button.click()
                self.assertEqual(window.pages.currentRow(), 0)
                self.assertIn("Page 1-2 word join", window.suggestions.currentItem().text())
                window.accept_button.click()
                self.assertEqual(core.preview_book(project)[0], "Before During and Cap-\n\nital after.")
                window.reject_button.click()
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.tabs.tabText(0), "Review text (0)")
                with core.connect(project) as db:
                    joins = db.execute("SELECT left_page, status FROM page_joins ORDER BY left_page").fetchall()
                    self.assertEqual([(row["left_page"], row["status"]) for row in joins],
                                     [(1, "rejected"), (2, "rejected")])
                reopened.close()

    def test_manual_chapter_cursor_navigation_and_reopen(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                raw = "Emoji \U0001f600\n\nNew chapter"
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult(raw, "raw")))
                window = app.Window()
                window.load_project(project)
                position = raw.index("New chapter")
                cursor = window.text.textCursor()
                cursor.setPosition(len(raw[:position].encode("utf-16-le")) // 2)
                window.text.setTextCursor(cursor)
                with patch.object(app.QInputDialog, "getText", return_value=("Opening", True)):
                    window.add_chapter_button.click()
                self.assertEqual(window.chapters.count(), 1)
                with core.connect(project) as db:
                    self.assertEqual(db.execute("SELECT raw_offset FROM chapters").fetchone()[0], position)
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.chapters.count(), 1)
                reopened.go_to_chapter(reopened.chapters.item(0))
                self.assertEqual(reopened.text.textCursor().position(),
                                 len(raw[:position].encode("utf-16-le")) // 2)
                reopened.chapters.setCurrentRow(0)
                reopened.reject_chapter_button.click()
                self.assertNotIn("# Opening", core.preview_book(project)[0])
                reopened.accept_chapter_button.click()
                self.assertIn("# Opening", core.preview_book(project)[0])
                reopened.remove_chapter_action.trigger()
                self.assertEqual(reopened.chapters.count(), 0)
                reopened.close()

    def test_only_accepted_chapters_are_highlighted_and_follow_corrections(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 2)
                raw = "\U0001f600 the quik fox\n\n# 1\n\n## Notes"
                result = core.OcrResult(
                    raw, "raw", layout="{}",
                    chapters=(core.ChapterCandidate("1", raw.index("# 1"), "one", True),
                              core.ChapterCandidate("Notes", raw.index("## Notes"), "notes")),
                )
                core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
                window = app.Window()
                window.load_project(project)
                highlights = window.text.extraSelections()
                self.assertEqual([highlight.cursor.selectedText() for highlight in highlights], ["# 1"])
                self.assertNotEqual(window.chapters.item(0).background(), window.chapters.item(1).background())
                self.assertEqual(window.text.toPlainText(), raw)

                window.suggestions.setCurrentRow(0)
                window.accept_button.click()
                corrected = raw.replace("quik", "quick")
                highlights = window.text.extraSelections()
                self.assertEqual(window.text.toPlainText(), corrected)
                self.assertEqual(highlights[0].cursor.selectedText(), "# 1")
                self.assertEqual(highlights[0].cursor.selectionStart(),
                                 len(corrected[:corrected.index("# 1")].encode("utf-16-le")) // 2)

                cursor = window.text.textCursor()
                cursor.setPosition(len(corrected.encode("utf-16-le")) // 2)
                window.text.setTextCursor(cursor)
                with patch.object(app.QInputDialog, "getText", return_value=("End", True)):
                    window.add_chapter_button.click()
                end_highlight = window.text.extraSelections()[-1]
                self.assertFalse(end_highlight.cursor.hasSelection())
                self.assertTrue(end_highlight.format.property(QTextFormat.Property.FullWidthSelection))
                window.remove_chapter_action.trigger()

                window.chapters.setCurrentRow(1)
                window.accept_chapter_button.click()
                self.assertEqual([h.cursor.selectedText() for h in window.text.extraSelections()],
                                 ["# 1", "## Notes"])
                window.chapters.setCurrentRow(0)
                window.reject_chapter_button.click()
                self.assertEqual([h.cursor.selectedText() for h in window.text.extraSelections()], ["## Notes"])
                window.pages.setCurrentRow(1)
                self.assertEqual(window.text.extraSelections(), [])
                window.pages.setCurrentRow(0)
                self.assertEqual([h.cursor.selectedText() for h in window.text.extraSelections()], ["## Notes"])
                with core.connect(project) as db:
                    self.assertEqual(db.execute("SELECT raw_text FROM pages WHERE number = 1").fetchone()[0], raw)
                window.close()

    def test_unplaced_candidate_navigates_and_can_be_placed(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 2)
                results = iter([
                    core.OcrResult("First\n\nChapter", "raw", layout="{}",
                                   chapters=(core.ChapterCandidate("Heading", None, "block"),)),
                    core.OcrResult("Second page", "raw"),
                ])
                manager = types.SimpleNamespace(recognize=lambda *args: next(results))
                core.process_page(project, 1, Checker(), manager)
                core.process_page(project, 2, Checker(), manager)
                window = app.Window()
                window.load_project(project)
                window.pages.setCurrentRow(1)
                window.chapters.setCurrentRow(0)
                self.assertEqual(window.pages.currentRow(), 0)
                cursor = window.text.textCursor()
                cursor.setPosition(7)
                window.text.setTextCursor(cursor)
                with patch.object(app.QInputDialog, "getText", return_value=("Heading", True)):
                    window.place_chapter_action.trigger()
                window.accept_chapter_button.click()
                with core.connect(project) as db:
                    chapter = db.execute("SELECT raw_offset, status FROM chapters").fetchone()
                    self.assertEqual((chapter["raw_offset"], chapter["status"]), (7, "accepted"))
                window.close()

    def test_workspace_tabs_preserve_page_cursor_and_scroll(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                raw = "\n".join(f"Line {number}: some reviewed text" for number in range(200))
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult(raw, "raw")))
                window = app.Window()
                window.resize(1400, 800)
                window.load_project(project)
                window.show()
                self.application.processEvents()
                splitter = window.findChild(QSplitter)
                self.assertEqual(splitter.count(), 3)
                cursor = window.text.textCursor()
                cursor.setPosition(100)
                window.text.setTextCursor(cursor)
                scrollbar = window.text.verticalScrollBar()
                scrollbar.setValue(scrollbar.maximum() // 2)
                scroll = scrollbar.value()
                self.assertGreater(scroll, 0)
                for tab in (1, 2, 1, 0):
                    window.tabs.setCurrentIndex(tab)
                    self.application.processEvents()
                    self.assertEqual(window.pages.currentRow(), 0)
                    self.assertEqual(window.text.toPlainText(), raw)
                    self.assertEqual(window.text.textCursor().position(), 100)
                    self.assertEqual(scrollbar.value(), scroll)
                window.tabs.setCurrentIndex(2)
                self.application.processEvents()
                preview_scrollbar = window.preview_text.verticalScrollBar()
                preview_scrollbar.setValue(preview_scrollbar.maximum() // 2)
                preview_scroll = preview_scrollbar.value()
                self.assertGreater(preview_scroll, 0)
                window.tabs.setCurrentIndex(0)
                window.tabs.setCurrentIndex(2)
                self.application.processEvents()
                self.assertEqual(preview_scrollbar.value(), preview_scroll)
                window.close()

    def test_book_preview_refreshes_and_reports_errors_in_the_workspace(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 2)
                result = core.OcrResult(
                    "the quik fox", "raw", layout="{}",
                    chapters=(core.ChapterCandidate("Unplaced", None, "heading"),),
                )
                core.process_page(project, 1, Checker(), types.SimpleNamespace(recognize=lambda *args: result))
                window = app.Window()
                self.assertFalse(window.tabs.isTabEnabled(2))
                window.load_project(project)
                with patch.object(window, "error") as error:
                    window.tabs.setCurrentIndex(2)
                    self.assertIn("Complete all selected pages", window.preview_message.text())
                    self.assertEqual(window.preview_text.toPlainText(), "")
                    error.assert_not_called()
                self.assertTrue(window.text.isHidden())
                self.assertTrue(window.text_header.isHidden())
                self.assertTrue(window.next_issue_button.isHidden())

                core.process_page(project, 2, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("end", "raw")))
                window.refresh_pages()
                self.assertEqual(window.preview_text.toPlainText(), "the quik fox\n\nend")
                self.assertIn("chapter position needs to be placed", window.preview_warnings.toPlainText())
                self.assertFalse(window.preview_warnings.isHidden())
                window.tabs.setCurrentIndex(0)
                self.assertFalse(window.text.isHidden())
                self.assertFalse(window.text_header.isHidden())
                self.assertFalse(window.next_issue_button.isHidden())
                window.suggestions.setCurrentRow(0)
                window.accept_button.click()
                window.tabs.setCurrentIndex(2)
                self.assertEqual(window.preview_text.toPlainText(), "the quick fox\n\nend")

                window.worker = QProcess(window)
                window.update_buttons()
                self.assertFalse(window.tabs.isTabEnabled(2))
                self.assertNotEqual(window.tabs.currentIndex(), 2)
                window.worker = None
                window.update_buttons()
                self.assertTrue(window.tabs.isTabEnabled(2))
                window.tabs.setCurrentIndex(2)

                other = core.create_project(fixture, core.inspect_archive(fixture), 1, 1, "Other")
                window.load_project(other)
                self.assertEqual(window.preview_text.toPlainText(), "")
                self.assertIn("Complete all selected pages", window.preview_message.text())
                self.assertTrue(window.preview_warnings.isHidden())
                window.close()

    def test_next_review_issue_counts_stale_items_and_each_join_once(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 3)
                texts = ["wouldn't quik promulga-", "tion then end-", "ing and quik"]
                with core.connect(project) as db:
                    for number, text in enumerate(texts, 1):
                        db.execute("UPDATE pages SET status = 'complete', raw_text = ? WHERE number = ?",
                                   (text, number))
                    for number, original, replacement, status in (
                            (1, "wouldn", "would", "accepted"),
                            (1, "quik", "quick", "pending"),
                            (3, "quik", "quick", "pending")):
                        start = texts[number - 1].index(original)
                        db.execute(
                            "INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (number, start, start + len(original), original, replacement, status),
                        )
                    db.execute("INSERT INTO page_joins VALUES (1, 2, 'promulga', 'tion', 'pending', 'pending')")
                    db.execute("INSERT INTO page_joins VALUES (2, 3, 'changed', 'ing', 'accepted', 'accepted')")
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.tabs.tabText(0), "Review text (5)")
                self.assertTrue(window.next_issue_button.isEnabled())
                with patch.object(window, "error") as error:
                    window.next_issue_button.click()
                    self.assertIn("stale: partial apostrophe", window.suggestions.currentItem().text())
                    window.reject_button.click()
                    self.assertEqual(window.tabs.tabText(0), "Review text (4)")
                    window.next_issue_button.click()
                    self.assertIn("quik -> quick", window.suggestions.currentItem().text())
                    window.next_issue_button.click()
                    self.assertIn("Page 1-2 word join", window.suggestions.currentItem().text())
                    window.pages.setCurrentRow(1)
                    window.suggestions.setCurrentRow(0)
                    self.assertIn("Page 1-2 word join", window.suggestions.currentItem().text())
                    window.next_issue_button.click()
                    self.assertIn("[stale] Page 2-3", window.suggestions.currentItem().text())
                    window.pages.setCurrentRow(0)
                    window.suggestions.setCurrentRow(window.suggestions.count() - 1)
                    window.reject_button.click()
                    self.assertEqual(window.tabs.tabText(0), "Review text (3)")
                    window.next_issue_button.click()
                    self.assertEqual(window.pages.currentRow(), 1)
                    self.assertIn("[stale] Page 2-3", window.suggestions.currentItem().text())
                    window.next_issue_button.click()
                    self.assertEqual(window.pages.currentRow(), 2)
                    self.assertIn("quik -> quick", window.suggestions.currentItem().text())
                    window.next_issue_button.click()
                    self.assertEqual(window.pages.currentRow(), 0)
                    self.assertIn("quik -> quick", window.suggestions.currentItem().text())
                error.assert_not_called()
                window.close()

    def test_next_chapter_issue_counts_unplaced_and_wraps(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 3)
                with core.connect(project) as db:
                    for number, text in enumerate(("Heading\n\nBody", "Another chapter", "Last"), 1):
                        db.execute("UPDATE pages SET status = 'complete', raw_text = ? WHERE number = ?",
                                   (text, number))
                    db.execute(
                        "INSERT INTO suggestions (page_number, start, end, original, replacement, status) "
                        "VALUES (1, 0, 9, 'Heading\n\n', '', 'accepted')"
                    )
                    for page, offset, title, status in (
                            (1, 2, "Hidden", "accepted"),
                            (1, None, "Unplaced", "pending"),
                            (1, None, "Rejected", "rejected"),
                            (2, 0, "Candidate", "pending"),
                            (3, 0, "Placed", "accepted")):
                        db.execute(
                            "INSERT INTO chapters (page_number, raw_offset, title, origin, status, default_status) "
                            "VALUES (?, ?, ?, 'marker', ?, ?)",
                            (page, offset, title, status, status),
                        )
                window = app.Window()
                window.load_project(project)
                window.tabs.setCurrentIndex(1)
                self.assertEqual(window.tabs.tabText(1), "Chapters (3)")
                with patch.object(window, "error") as error:
                    window.next_issue_button.click()
                    self.assertIn("Hidden", window.chapters.currentItem().text())
                    window.next_issue_button.click()
                    self.assertIn("Unplaced", window.chapters.currentItem().text())
                    window.next_issue_button.click()
                    self.assertEqual(window.pages.currentRow(), 1)
                    self.assertIn("Candidate", window.chapters.currentItem().text())
                    window.accept_chapter_button.click()
                    self.assertEqual(window.tabs.tabText(1), "Chapters (2)")
                    window.next_issue_button.click()
                    self.assertIn("Hidden", window.chapters.currentItem().text())
                    window.reject_chapter_button.click()
                    window.next_issue_button.click()
                    self.assertIn("Unplaced", window.chapters.currentItem().text())
                    window.reject_chapter_button.click()
                    self.assertEqual(window.tabs.tabText(1), "Chapters (0)")
                    self.assertFalse(window.next_issue_button.isEnabled())
                error.assert_not_called()
                window.close()

    def test_rename_selected_chapter_without_moving_and_reopen(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("First\n\nChapter", "raw")))
                chapter_id = core.add_chapter(project, 1, 7, "Original")
                window = app.Window()
                window.load_project(project)
                window.tabs.setCurrentIndex(1)
                window.chapters.setCurrentRow(0)
                with core.connect(project) as db:
                    before = dict(db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone())
                with patch.object(app.QInputDialog, "getText", return_value=("Renamed", True)) as prompt:
                    window.rename_chapter_action.trigger()
                self.assertEqual(prompt.call_args.kwargs["text"], "Original")
                self.assertIn("Renamed", window.chapters.currentItem().text())
                with patch.object(window, "error") as error, \
                     patch.object(app.QInputDialog, "getText", return_value=("  ", True)):
                    window.rename_chapter_action.trigger()
                error.assert_called_once()
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertIn("Renamed", reopened.chapters.item(0).text())
                with core.connect(project) as db:
                    after = dict(db.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone())
                self.assertEqual(after, {**before, "title": "Renamed"})
                reopened.close()

    def test_edit_page_rejoins_fragments_and_can_be_undone_after_reopen(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                raw = "pente-conters and quik"
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult(raw, "raw")))
                with core.connect(project) as db:
                    for word in ("pente", "conters"):
                        start = raw.index(word)
                        db.execute(
                            "INSERT INTO suggestions (page_number, start, end, original, replacement) "
                            "VALUES (1, ?, ?, ?, ?)", (start, start + len(word), word, word + "x")
                        )
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.tabs.tabText(0), "Review text (3)")
                window.edit_page_button.click()
                self.assertFalse(window.text.isReadOnly())
                self.assertFalse(window.pages.isEnabled())
                self.assertFalse(window.tabs.isEnabled())
                window.text.setPlainText("penteconters and quik")
                window.refresh_pages()
                self.assertEqual(window.text.toPlainText(), "penteconters and quik")
                window.save_page_button.click()
                self.assertTrue(window.text.isReadOnly())
                self.assertEqual(window.tabs.tabText(0), "Review text (1)")
                self.assertIn("superseded by page edit", window.suggestions.item(0).text())
                self.assertFalse(window.suggestions.item(0).flags() & Qt.ItemFlag.ItemIsEnabled)
                window.close()
                reopened = app.Window()
                reopened.load_project(project)
                self.assertEqual(reopened.text.toPlainText(), "penteconters and quik")
                self.assertFalse(reopened.undo_page_edit_button.isHidden())
                reopened.undo_page_edit_button.click()
                self.assertEqual(reopened.text.toPlainText(), raw)
                self.assertEqual(reopened.tabs.tabText(0), "Review text (3)")
                reopened.close()

    def test_edit_cancel_close_confirmation_and_concurrent_change(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("the quik fox", "raw")))
                window = app.Window()
                window.load_project(project)
                window.show()
                window.edit_page_button.click()
                window.text.setPlainText("changed text")
                with patch.object(app.QMessageBox, "question", return_value=app.QMessageBox.StandardButton.No):
                    window.close()
                self.assertTrue(window.isVisible())
                self.assertEqual(window.text.toPlainText(), "changed text")
                window.cancel_page_button.click()
                self.assertEqual(window.text.toPlainText(), "the quik fox")
                window.edit_page_button.click()
                window.text.setPlainText("my unsaved edit")
                with core.connect(project) as db:
                    suggestion = db.execute("SELECT id FROM suggestions").fetchone()[0]
                core.set_decision(project, suggestion, "accepted")
                with patch.object(window, "error") as error:
                    window.save_page_button.click()
                error.assert_called_once()
                self.assertIn("changed while editing", str(error.call_args.args[1]))
                self.assertEqual(window.text.toPlainText(), "my unsaved edit")
                self.assertFalse(window.text.isReadOnly())
                window.cancel_page_button.click()
                self.assertEqual(window.text.toPlainText(), "the quick fox")
                window.close()

    def test_existing_project_gains_page_edit_storage_on_open(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                core.process_page(project, 1, Checker(), types.SimpleNamespace(
                    recognize=lambda *args: core.OcrResult("old text", "raw")))
                with core.connect(project) as db:
                    db.execute("DROP TABLE page_edit_superseded")
                    db.execute("DROP TABLE page_edit_changes")
                    db.execute("DROP TABLE page_edits")
                window = app.Window()
                window.load_project(project)
                window.edit_page_button.click()
                window.text.setPlainText("edited text")
                window.save_page_button.click()
                self.assertEqual(window.text.toPlainText(), "edited text")
                window.undo_page_edit_button.click()
                self.assertEqual(window.text.toPlainText(), "old text")
                window.close()

    def test_dictionary_bulk_suppresses_pending_words_and_removal_restores_them(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 2)
                spelling = lambda text: [
                    (match.start(), match.end(), match.group(), None)
                    for match in core.WORD.finditer(text)
                ]
                for number in (1, 2):
                    core.process_page(project, number, Checker(), types.SimpleNamespace(
                        recognize=lambda *args: core.OcrResult("Zappa zappa", "raw")), spelling)
                with core.connect(project) as db:
                    reviewed = [row["id"] for row in db.execute(
                        "SELECT id FROM suggestions WHERE page_number = 2 ORDER BY start"
                    )]
                core.set_custom_correction(project, reviewed[0], "Tappa")
                core.set_decision(project, reviewed[1], "rejected")
                window = app.Window()
                window.load_project(project)
                self.assertEqual(window.tabs.tabText(0), "Review text (2)")
                self.assertIn("no replacement suggested", window.suggestions.item(0).text())
                row = window.suggestions.itemWidget(window.suggestions.item(0))
                self.assertFalse(row.findChild(QPushButton, "inlineAccept").isEnabled())
                window.suggestions.setCurrentRow(0)
                window.correct_word_button.click()
                self.assertEqual(window.tabs.tabText(0), "Review text (0)")
                self.assertEqual(window.suggestions.count(), 0)
                with core.connect(project) as db:
                    self.assertEqual(list(core.dictionary_words(db).values()), ["Zappa"])
                    self.assertEqual(db.execute(
                        "SELECT count(*) FROM suggestions WHERE status = 'pending'"
                    ).fetchone()[0], 2)
                    self.assertEqual([row["status"] for row in db.execute(
                        "SELECT status FROM suggestions WHERE page_number = 2 ORDER BY start"
                    )], ["accepted", "rejected"])
                window.pages.setCurrentRow(1)
                self.assertEqual(window.suggestions.count(), 2)
                window.pages.setCurrentRow(0)
                with patch.object(app.QInputDialog, "getMultiLineText", return_value=("", True)):
                    window.dictionary_button.click()
                self.assertEqual(window.tabs.tabText(0), "Review text (2)")
                self.assertEqual(window.suggestions.count(), 2)
                window.close()

    def test_dictionary_bulk_entry_validates_without_losing_existing_words(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-ui-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
                window = app.Window()
                window.load_project(project)
                with patch.object(app.QInputDialog, "getMultiLineText",
                                  return_value=("Zappa\nMüller\nZAPPA", True)):
                    window.dictionary_button.click()
                with core.connect(project) as db:
                    self.assertEqual(set(core.dictionary_words(db)), {"zappa", "müller"})
                with patch.object(app.QInputDialog, "getMultiLineText", return_value=("two words", True)), \
                     patch.object(window, "error") as error:
                    window.dictionary_button.click()
                self.assertIn("single word", str(error.call_args.args[1]))
                with core.connect(project) as db:
                    self.assertEqual(set(core.dictionary_words(db)), {"zappa", "müller"})
                window.close()


if __name__ == "__main__":
    unittest.main()
