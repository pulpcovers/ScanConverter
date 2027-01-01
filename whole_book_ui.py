"""Whole-book editing interface backed by the persistent document."""

import html
import io
import json
import re
import sqlite3
import sys
import zipfile
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6.QtCore import QMimeData, QProcess, QThread, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QCloseEvent, QDropEvent, QFont, QKeyEvent, QKeySequence, QPixmap, QShortcut, QTextBlockFormat,
    QTextCharFormat, QTextCursor, QTextFormat,
)
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSplitter, QTextEdit, QVBoxLayout, QWidget,
)

import core
from book_document import (
    BlockKind, BookText, Review, _changed_span, boundary_pages, boundary_word_join, ensure_history_format,
    heading_level, insert_scene_break,
    load_document, move_history,
    paragraph_boundary_range, remap_word_join, remove_scene_break, replace_text, resolve_boundary_manually,
    resolve_as_literal, save_document, set_block_alignment, set_block_kind, set_chapter_decision,
    set_dictionary, set_join_decision, set_paragraph_decision, set_removal_decision,
    set_review_decision, set_review_replacement, set_style,
)
from book_import import classify_protected_heading, initialize_project
from book_exports import export_document
from book_spellcheck import recheck_issues, saved_ocr_candidates
from dictionary_utils import dictionary_key
from epub_export import export_epub, validate_epub_metadata
from project_files import PROJECTS, PROJECT_EXTENSION, create_project_file, read_project_file
from publication_metadata import (
    PublicationMetadata, generated_epub_identifier, load_metadata, read_cover, save_metadata,
)

_SCENE_TEXT = "* * *"
_INTERNAL_MIME = "application/x-scanconverter-book-text"


def _failed_page_summary(numbers: Sequence[int]) -> str:
    if not numbers:
        return ""
    shown = ", ".join(str(number) for number in numbers[:8])
    if len(numbers) > 8:
        shown += f", ... ({len(numbers)} total)"
    return (f"Failed OCR pages: {shown}. Select a failed page for details, then choose "
            "Process / retry pages.")


class _QtPositions(Sequence[int]):
    """UTF-16 offsets of each Python position, stored sparsely as the astral characters' positions."""

    def __init__(self, length: int, astral: list[int]):
        self.length = length
        self.astral = astral
        self.astral_qt = [position + index for index, position in enumerate(astral)]

    def __len__(self) -> int:
        return self.length + 1

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[item] for item in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError("Qt position index out of range.")
        return index + bisect_left(self.astral, index)


_ASTRAL = re.compile("[\U00010000-\U0010FFFF]")


class _Projection:
    def __init__(self, book: BookText):
        source = book.text
        self.scenes = tuple(sorted({block.start for block in book.blocks if block.kind == "scene_break"}))
        self.scene_starts = tuple(position + len(_SCENE_TEXT) * index
                                  for index, position in enumerate(self.scenes))
        self.scene_ends = tuple(position + len(_SCENE_TEXT) for position in self.scene_starts)
        self.qt: Sequence[int]
        if not self.scenes:
            self.text = source
        else:
            parts = []
            previous = 0
            for position in self.scenes:
                parts.extend((source[previous:position], _SCENE_TEXT))
                previous = position
            parts.append(source[previous:])
            self.text = "".join(parts)
        astral = [match.start() for match in _ASTRAL.finditer(self.text)]
        self.qt = _QtPositions(len(self.text), astral) if astral else range(len(self.text) + 1)

    def display_position(self, position: int) -> int:
        return position + len(_SCENE_TEXT) * bisect_right(self.scenes, position)

    def model_position(self, position: int) -> int:
        index = bisect_right(self.scene_starts, position) - 1
        if index >= 0 and position < self.scene_ends[index]:
            return self.scenes[index]
        return position - len(_SCENE_TEXT) * bisect_right(self.scene_ends, position)

    def python_position(self, qt_position: int) -> int:
        if isinstance(self.qt, _QtPositions):
            index = qt_position - bisect_left(self.qt.astral_qt, qt_position)
        else:
            index = bisect_left(self.qt, qt_position)
        if not 0 <= index < len(self.qt) or self.qt[index] != qt_position:
            raise ValueError("The selection splits a Unicode character.")
        return index

    def selection(self, start: int, end: int) -> tuple[int, int]:
        first, last = self.python_position(start), self.python_position(end)
        index = bisect_right(self.scene_ends, first)
        if first < last and index < len(self.scenes) and self.scene_starts[index] < last:
            raise ValueError("Use the scene-break control to change a scene break.")
        if first == last:
            index = bisect_right(self.scene_starts, first) - 1
            if index >= 0 and self.scene_starts[index] < first < self.scene_ends[index]:
                raise ValueError("Use the scene-break control to change a scene break.")
        return self.model_position(first), self.model_position(last)


class _BookEdit(QTextEdit):
    history_requested = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.join_previous_paragraph: Callable[[], bool] | None = None
        self._drop_confirmed = False

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.isReadOnly():
            super().keyPressEvent(event)
            return
        if event.matches(QKeySequence.StandardKey.Undo):
            self.history_requested.emit(True)
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Redo):
            self.history_requested.emit(False)
            event.accept()
            return
        if (event.key() == Qt.Key.Key_Backspace and event.modifiers() == Qt.KeyboardModifier.NoModifier
                and not self.textCursor().hasSelection() and self.join_previous_paragraph is not None
                and self.join_previous_paragraph()):
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            cursor = self.textCursor()
            cursor.insertText("\n" if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else "\n\n")
            self.setTextCursor(cursor)
            return
        super().keyPressEvent(event)

    def createMimeDataFromSelection(self) -> QMimeData:
        # Qt's own selection data reports a fixed format list, so copy it into plain QMimeData to add the marker.
        selection = super().createMimeDataFromSelection()
        data = QMimeData()
        for mime_format in selection.formats():
            data.setData(mime_format, selection.data(mime_format))
        data.setData(_INTERNAL_MIME, b"1")
        return data

    @staticmethod
    def _drops_formatting(source: QMimeData) -> bool:
        # Only external rich text loses formatting; the editor's own copies are stored as plain text anyway.
        return source.hasHtml() and not source.hasFormat(_INTERNAL_MIME)

    def _confirm_plain_text(self) -> bool:
        return QMessageBox.question(
            self, "Paste as plain text?",
            "Pasted formatting is not supported. Paste only the text?",
        ) == QMessageBox.StandardButton.Yes

    def insertFromMimeData(self, source: QMimeData) -> None:
        if self.isReadOnly():
            return
        if not source.hasText():
            QMessageBox.warning(self, "Paste unavailable", "Only plain text can be pasted.")
            return
        if not self._drop_confirmed and self._drops_formatting(source) and not self._confirm_plain_text():
            return
        self.insertPlainText(source.text())

    def dropEvent(self, event: QDropEvent) -> None:
        # Qt deletes a drag-moved selection before calling insertFromMimeData, so any confirmation
        # must happen here; a declined drop is ignored before anything is removed.
        source = event.mimeData()
        if (not self.isReadOnly() and source is not None and source.hasText()
                and self._drops_formatting(source) and not self._confirm_plain_text()):
            event.ignore()
            return
        self._drop_confirmed = True
        try:
            super().dropEvent(event)
        finally:
            self._drop_confirmed = False


class _ReviewThread(QThread):
    def __init__(self, project: Path, book: BookText, revision: int, parent: QWidget) -> None:
        super().__init__(parent)
        self.project = project
        self.book = book
        self.revision = revision
        self.result: BookText | None = None
        self.error = ""

    def run(self) -> None:
        from language_tool import language_tool

        try:
            with core.connect(self.project) as db:
                db.execute("BEGIN")
                row = db.execute("SELECT revision FROM book_document WHERE id = 1").fetchone()
                if row is None or row["revision"] != self.revision:
                    raise ValueError("The book changed before the recheck started.")
                evidence = saved_ocr_candidates(db)
            with language_tool() as checker:
                self.result = recheck_issues(self.book, checker, evidence)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.error = str(exc)


class BookMetadataDialog(QDialog):
    def __init__(self, metadata: PublicationMetadata, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Book metadata")
        self.resize(720, 760)
        self.cover = metadata.cover
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("All fields are optional while preparing the book."))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        form = QFormLayout(content)
        self.title_input = QLineEdit(metadata.title)
        self.authors_input = QPlainTextEdit("\n".join(metadata.authors))
        self.authors_input.setPlaceholderText("One author per line")
        self.language_input = QLineEdit(metadata.language)
        self.language_input.setPlaceholderText("Language tag, e.g. en or en-US")
        self.publisher_input = QLineEdit(metadata.publisher)
        self.date_input = QLineEdit(metadata.publication_date)
        self.date_input.setPlaceholderText("e.g. 1950 or 1950-01-01")
        self.description_input = QPlainTextEdit(metadata.description)
        self.rights_input = QPlainTextEdit(metadata.rights)
        self.identifier_input = QLineEdit(metadata.identifier)
        self.subjects_input = QPlainTextEdit("\n".join(metadata.subjects))
        self.subjects_input.setPlaceholderText("One subject or genre per line")
        for field in (self.authors_input, self.subjects_input):
            field.setMaximumHeight(65)
        for field in (self.description_input, self.rights_input):
            field.setMaximumHeight(85)
        for label, field in (
                ("Title", self.title_input), ("Author(s)", self.authors_input),
                ("Language", self.language_input), ("Publisher", self.publisher_input),
                ("Publication date", self.date_input), ("Description", self.description_input),
                ("Rights", self.rights_input), ("Identifier / ISBN", self.identifier_input),
                ("Subjects or genres", self.subjects_input)):
            form.addRow(label, field)
        cover_widget = QWidget()
        cover_layout = QHBoxLayout(cover_widget)
        cover_layout.setContentsMargins(0, 0, 0, 0)
        self.cover_preview = QLabel("No cover")
        self.cover_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_preview.setFixedSize(160, 200)
        cover_layout.addWidget(self.cover_preview)
        cover_controls = QVBoxLayout()
        self.cover_status = QLabel()
        self.cover_status.setTextFormat(Qt.TextFormat.PlainText)
        self.cover_status.setWordWrap(True)
        self.choose_cover_button = QPushButton("Choose cover...")
        self.clear_cover_button = QPushButton("Remove cover")
        cover_controls.addWidget(self.cover_status)
        cover_controls.addWidget(self.choose_cover_button)
        cover_controls.addWidget(self.clear_cover_button)
        cover_controls.addStretch()
        cover_layout.addLayout(cover_controls, 1)
        form.addRow("Cover image", cover_widget)
        scroll.setWidget(content)
        layout.addWidget(scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.choose_cover_button.clicked.connect(self.choose_cover)
        self.clear_cover_button.clicked.connect(self.clear_cover)
        self.refresh_cover()

    def refresh_cover(self) -> None:
        if self.cover is None:
            self.cover_preview.clear()
            self.cover_preview.setText("No cover")
            self.cover_status.setText("Optional PNG or JPEG image.")
            self.clear_cover_button.setEnabled(False)
            return
        preview = QPixmap()
        if not preview.loadFromData(self.cover.thumbnail, "PNG"):
            raise ValueError("The cover preview could not be displayed.")
        self.cover_preview.setPixmap(preview)
        self.cover_status.setText(f"{self.cover.name}\n{self.cover.width} x {self.cover.height} "
                                  f"({self.cover.media_type})")
        self.clear_cover_button.setEnabled(True)

    def choose_cover(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "Choose cover image", str(core.ROOT), "PNG or JPEG images (*.png *.jpg *.jpeg)"
        )
        if not filename:
            return
        try:
            cover = read_cover(Path(filename))
            previous = self.cover
            self.cover = cover
            try:
                self.refresh_cover()
            except ValueError:
                self.cover = previous
                self.refresh_cover()
                raise
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Cannot use cover image", str(exc))

    def clear_cover(self) -> None:
        self.cover = None
        self.refresh_cover()

    def values(self) -> PublicationMetadata:
        return PublicationMetadata(
            title=self.title_input.text().strip(),
            authors=tuple(line.strip() for line in self.authors_input.toPlainText().splitlines() if line.strip()),
            language=self.language_input.text().strip(),
            publisher=self.publisher_input.text().strip(),
            publication_date=self.date_input.text().strip(),
            description=self.description_input.toPlainText().strip(),
            rights=self.rights_input.toPlainText().strip(),
            identifier=self.identifier_input.text().strip(),
            subjects=tuple(line.strip() for line in self.subjects_input.toPlainText().splitlines() if line.strip()),
            cover=self.cover,
        )


class WholeBookWindow(QMainWindow):
    def __init__(self, preflight_class=None, file_task_dialog_class=None) -> None:
        super().__init__()
        self.setWindowTitle("ScanConverter - whole-book editor")
        self.resize(1500, 900)
        self.project: Path | None = None
        self.book: BookText | None = None
        self.revision = 0
        self.projection: _Projection | None = None
        self.worker: QProcess | None = None
        self.spelling_worker: _ReviewThread | None = None
        self.worker_error = ""
        self.worker_stderr = ""
        self.unsaved = False
        self.rendering = False
        self.following = True
        self.scan_number: int | None = None
        self.pending_issue_rows: list[int] = []
        self.outline_rows: list[tuple[str, str, int]] = []
        self.issue_rows: list[tuple[str, str, str, bool]] = []
        self.typing_style: tuple[bool, bool] | None = None
        self.typing_cursor: int | None = None
        self.pending_base: BookText | None = None
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(500)
        self.save_timer.timeout.connect(self.save_pending)
        self.preflight_class = preflight_class
        self.file_task_dialog_class = file_task_dialog_class
        self.follow_timer = QTimer(self)
        self.follow_timer.setSingleShot(True)
        self.follow_timer.setInterval(120)
        self.follow_timer.timeout.connect(self.update_follow_scan)
        # Typing defers the whole-book outline/issue rebuild; ensure_book_lists() flushes it on demand.
        self.lists_timer = QTimer(self)
        self.lists_timer.setSingleShot(True)
        self.lists_timer.setInterval(150)
        self.lists_timer.timeout.connect(self.refresh_deferred_lists)

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        toolbar = QHBoxLayout()
        self.import_button = QPushButton("Import")
        menu = QMenu(self.import_button)
        menu.addAction("PDF or archive...", self.import_file)
        menu.addAction("Image folder...", self.import_folder)
        self.import_button.setMenu(menu)
        self.open_button = QPushButton("Open project")
        self.process_button = QPushButton("Process / retry pages")
        self.metadata_button = QPushButton("Book metadata...")
        self.export_button = QPushButton("Export")
        export_menu = QMenu(self.export_button)
        for label, format in (("Markdown (.md)", "md"), ("Word document (.docx)", "docx"),
                              ("OpenDocument (.odt)", "odt"), ("EPUB 3 (.epub)", "epub")):
            export_menu.addAction(label, lambda _checked=False, format=format: self.export_book(format))
        self.export_button.setMenu(export_menu)
        self.dictionary_button = QPushButton("Project dictionary...")
        self.recheck_button = QPushButton("Recheck issues")
        self.undo_button = QPushButton("Undo")
        self.redo_button = QPushButton("Redo")
        self.reload_button = QPushButton("Reload saved")
        for button in (self.import_button, self.open_button, self.process_button, self.metadata_button,
                       self.export_button, self.dictionary_button,
                       self.recheck_button,
                       self.undo_button, self.redo_button, self.reload_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.status = QLabel("Import a book or open a new-model project.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        splitter = QSplitter()
        layout.addWidget(splitter, 1)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.addWidget(QLabel("Pages"))
        self.pages = QListWidget()
        left_layout.addWidget(self.pages)
        self.page_error = QPlainTextEdit()
        self.page_error.setReadOnly(True)
        self.page_error.setAccessibleName("Page processing error")
        self.page_error.setMaximumHeight(90)
        self.page_error.hide()
        left_layout.addWidget(self.page_error)
        left_layout.addWidget(QLabel("Book outline"))
        self.outline = QListWidget()
        left_layout.addWidget(self.outline)
        splitter.addWidget(left)
        scan = QWidget()
        scan_layout = QVBoxLayout(scan)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.image = QLabel("Source page")
        self.image.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        scroll.setWidget(self.image)
        scan_layout.addWidget(scroll, 1)
        scan_controls = QHBoxLayout()
        self.previous = QPushButton("Previous scan")
        self.next = QPushButton("Next scan")
        self.follow = QPushButton("Follow text")
        self.scan_label = QLabel("No scan selected")
        for widget in (self.previous, self.next, self.follow, self.scan_label):
            scan_controls.addWidget(widget)
        scan_layout.addLayout(scan_controls)
        splitter.addWidget(scan)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        formatting = QHBoxLayout()
        self.bold_button = QPushButton("Bold")
        self.italic_button = QPushButton("Italic")
        self.part_button = QPushButton("Part")
        self.chapter_button = QPushButton("Chapter")
        self.section_button = QPushButton("Section")
        self.normal_button = QPushButton("Normal text")
        self.quote_button = QPushButton("Quote")
        self.center_button = QPushButton("Center")
        self.scene_button = QPushButton("Scene break")
        for button in (self.bold_button, self.italic_button, self.part_button, self.chapter_button,
                       self.section_button, self.normal_button, self.quote_button, self.center_button,
                       self.scene_button):
            formatting.addWidget(button)
        right_layout.addLayout(formatting)
        self.editor = _BookEdit()
        self.editor.join_previous_paragraph = self.join_previous_paragraph
        self.editor.setUndoRedoEnabled(False)
        self.editor.setAcceptRichText(False)
        right_layout.addWidget(self.editor, 3)
        right_layout.addWidget(QLabel("Review issues"))
        self.issues = QListWidget()
        right_layout.addWidget(self.issues, 1)
        self.boundary_controls = QWidget()
        boundary_layout = QHBoxLayout(self.boundary_controls)
        boundary_layout.setContentsMargins(0, 0, 0, 0)
        self.boundary_status = QLabel()
        self.boundary_status.setWordWrap(True)
        self.boundary_status.setTextFormat(Qt.TextFormat.PlainText)
        boundary_layout.addWidget(self.boundary_status, 1)
        self.continue_paragraph = QPushButton("Continue paragraph")
        self.separate_paragraphs = QPushButton("Separate paragraphs")
        boundary_layout.addWidget(self.continue_paragraph)
        boundary_layout.addWidget(self.separate_paragraphs)
        right_layout.addWidget(self.boundary_controls)
        decisions = QHBoxLayout()
        self.next_issue = QPushButton("Next issue")
        self.accept = QPushButton("Accept")
        self.reject = QPushButton("Reject")
        self.correction = QPushButton("Custom correction...")
        self.mark_correct = QPushButton("Mark word correct")
        self.literal = QPushButton("Keep markup as literal text")
        for button in (self.next_issue, self.accept, self.reject, self.correction, self.mark_correct, self.literal):
            decisions.addWidget(button)
        right_layout.addLayout(decisions)
        splitter.addWidget(right)
        splitter.setSizes([220, 500, 780])

        self.open_button.clicked.connect(self.open_project)
        self.process_button.clicked.connect(self.start_processing)
        self.metadata_button.clicked.connect(self.edit_metadata)
        self.dictionary_button.clicked.connect(self.edit_dictionary)
        self.recheck_button.clicked.connect(self.start_recheck)
        self.undo_button.clicked.connect(lambda: self.history(True))
        self.redo_button.clicked.connect(lambda: self.history(False))
        self.reload_button.clicked.connect(self.reload_saved)
        self.pages.currentItemChanged.connect(self.page_selected)
        self.previous.clicked.connect(lambda: self.browse(-1))
        self.next.clicked.connect(lambda: self.browse(1))
        self.follow.clicked.connect(self.follow_text)
        self.editor.textChanged.connect(self.text_changed)
        self.editor.cursorPositionChanged.connect(self.cursor_changed)
        self.editor.history_requested.connect(self.history)
        self.outline.itemClicked.connect(self.go_to_outline)
        self.outline.itemActivated.connect(self.go_to_outline)
        self.issues.itemSelectionChanged.connect(self.issue_selected)
        self.next_issue.clicked.connect(self.select_next_issue)
        self.accept.clicked.connect(lambda: self.decide("accepted"))
        self.reject.clicked.connect(lambda: self.decide("rejected"))
        self.correction.clicked.connect(self.custom_correction)
        self.mark_correct.clicked.connect(self.mark_word_correct)
        self.literal.clicked.connect(self.keep_literal)
        self.continue_paragraph.clicked.connect(lambda: self.change_paragraph("continue"))
        self.separate_paragraphs.clicked.connect(lambda: self.change_paragraph("separate"))
        self.bold_button.clicked.connect(lambda: self.toggle_style("bold"))
        self.italic_button.clicked.connect(lambda: self.toggle_style("italic"))
        structure_buttons: tuple[tuple[QPushButton, BlockKind], ...] = (
            (self.part_button, "part"), (self.chapter_button, "chapter"),
            (self.section_button, "section"), (self.normal_button, "paragraph"),
            (self.quote_button, "quote"),
        )

        def structure_action(kind: BlockKind) -> Callable[[bool], None]:
            def invoke(_checked: bool = False) -> None:
                self.change_kind(kind)
            return invoke

        for button, kind in structure_buttons:
            button.clicked.connect(structure_action(kind))
        self.center_button.clicked.connect(self.center_block)
        self.scene_button.clicked.connect(self.change_scene)
        self.shortcuts = []
        self.edit_shortcuts = []
        for sequence, action in ((QKeySequence.StandardKey.Undo, lambda: self.history(True)),
                                 (QKeySequence.StandardKey.Redo, lambda: self.history(False)),
                                 (QKeySequence.StandardKey.Bold, lambda: self.toggle_style("bold")),
                                 (QKeySequence.StandardKey.Italic, lambda: self.toggle_style("italic"))):
            shortcut = QShortcut(QKeySequence(sequence), self.editor)
            shortcut.activated.connect(action)
            self.shortcuts.append(shortcut)
            self.edit_shortcuts.append(shortcut)
        for key, action in (("A", lambda: self.decide("accepted")),
                            ("R", lambda: self.decide("rejected")), ("Space", self.select_next_issue)):
            shortcut = QShortcut(QKeySequence(key), self.issues)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(action)
            self.shortcuts.append(shortcut)
            if key != "Space":
                self.edit_shortcuts.append(shortcut)
        self.update_controls()

    def error(self, title: str, message: object) -> None:
        QMessageBox.critical(self, title, str(message))

    def update_controls(self) -> None:
        ready = self.book is not None and self.projection is not None and self.worker is None
        can_command = ready and not self.unsaved and self.spelling_worker is None
        self.editor.setReadOnly(not ready or self.spelling_worker is not None)
        self.import_button.setEnabled(self.worker is None and self.spelling_worker is None and not self.unsaved)
        self.open_button.setEnabled(self.worker is None and self.spelling_worker is None and not self.unsaved)
        self.process_button.setEnabled(self.project is not None and self.worker is None
                                       and self.spelling_worker is None and self.book is None)
        self.metadata_button.setEnabled(self.project is not None and self.worker is None
                                        and self.spelling_worker is None and not self.unsaved)
        self.reload_button.setEnabled(self.unsaved and self.worker is None and self.spelling_worker is None)
        self.recheck_button.setEnabled(can_command)
        self.export_button.setEnabled(can_command)
        self.next_issue.setEnabled(ready and bool(self.pending_issue_rows))
        for shortcut in self.edit_shortcuts:
            shortcut.setEnabled(can_command)
        for button in (self.dictionary_button, self.undo_button, self.redo_button, self.bold_button,
                       self.italic_button, self.part_button, self.chapter_button, self.section_button,
                       self.normal_button, self.quote_button, self.center_button, self.scene_button):
            button.setEnabled(can_command)
        review = self.current_issue()
        spelling = bool(can_command and review and review.kind == "spelling"
                        and review.status != "stale" and review.start is not None)
        actionable = bool(can_command and review and review.kind in ("spelling", "removal", "join", "chapter")
                          and review.status != "stale" and review.start is not None)
        if (can_command and review and review.kind == "join" and not actionable
                and self.book is not None and remap_word_join(self.book, review) is not None):
            actionable = True
        self.accept.setEnabled(actionable)
        self.reject.setEnabled(actionable)
        self.accept.setText("Accept")
        self.reject.setText("Reject")
        self.boundary_controls.setVisible(bool(review and review.kind == "boundary"))
        self.continue_paragraph.setEnabled(False)
        self.separate_paragraphs.setEnabled(False)
        if review and review.kind == "boundary" and self.book is not None:
            # Without an applicable join, Accept keeps the current text and marks the boundary reviewed.
            if review.status == "pending":
                self.accept.setText("Mark resolved")
                self.accept.setEnabled(can_command)
            try:
                left, right = boundary_pages(review)
                join = boundary_word_join(self.book, review)
                if join is not None and (join.status == "stale" or join.start is None or join.end is None):
                    join = remap_word_join(self.book, join)
                    if join is None:
                        raise ValueError("The split word changed and can no longer be located. Check the "
                                         "text, then choose Mark resolved.")
                if join is not None and join.status != "rejected":
                    start, end = join.start, join.end
                    text = self.book.text
                    context = (f"Pages {left}-{right}: {text[max(0, start - 60):start]}"
                               f"[{text[start:end]}]{text[end:end + 60]}")
                    context += ("\nThe word is joined. Choose Join word to confirm it, or Keep split."
                                if join.status == "accepted" else
                                "\nJoin the word across the page break, or keep it split.")
                    self.accept.setText("Join word")
                    self.reject.setText("Keep split")
                    self.accept.setEnabled(can_command)
                    self.reject.setEnabled(can_command)
                else:
                    start, end = paragraph_boundary_range(self.book, review)
                    text = self.book.text
                    context = f"Pages {left}-{right}: {text[max(0, start - 70):start]} | {text[end:end + 70]}"
                    self.continue_paragraph.setEnabled(can_command)
                    self.separate_paragraphs.setEnabled(can_command)
                reason = dict(review.details).get("reason")
                if reason:
                    context += f"\n{reason}"
                self.boundary_status.setText(context)
            except ValueError as exc:
                self.boundary_status.setText(str(exc))
        self.correction.setEnabled(bool(spelling and review and review.status in ("pending", "rejected")))
        self.mark_correct.setEnabled(bool(spelling and review and review.status == "pending"))
        self.literal.setEnabled(bool(can_command and review and review.kind == "unsupported"
                                     and review.status == "pending"))

    def import_file(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "Select a book", str(core.ROOT), "Supported books (*.pdf *.cbz *.zip *.rar *.cbr)"
        )
        if filename:
            self.import_source(Path(filename))

    def import_folder(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "Select an image folder", str(core.ROOT))
        if directory:
            self.import_source(Path(directory))

    def import_source(self, source: Path) -> None:
        from PySide6.QtWidgets import QDialog

        try:
            if self.preflight_class is None or self.file_task_dialog_class is None:
                from app import FileTaskDialog, Preflight
                self.preflight_class, self.file_task_dialog_class = Preflight, FileTaskDialog
            inventory = core.inspect_source(source)
            dialog = self.preflight_class(inventory, self)
            try:
                accepted = dialog.exec() == QDialog.DialogCode.Accepted
                first, last = dialog.first.value(), dialog.last.value()
            finally:
                if hasattr(dialog, "deleteLater"):
                    dialog.deleteLater()
                del dialog
            if not accepted:
                return
            name, ok = QInputDialog.getText(self, "Project name", "Project name:",
                                            text=source.name if source.is_dir() else source.stem)
            if not ok:
                return
            if source.is_file() and source.suffix.casefold() in {".rar", ".cbr"}:
                project = self.file_task_dialog_class(
                    lambda: core.create_project(source, inventory, first, last, name, whole_book=True), self,
                    "Importing RAR / CBR", "Preparing RAR support and copying pages.",
                ).run_task()
            else:
                project = core.create_project(source, inventory, first, last, name, whole_book=True)
            try:
                create_project_file(project, PROJECTS)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise ValueError(f"The workspace was created at {project}, but its project file failed: {exc}") from exc
            self.load_project(project)
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
            self.error("Import failed", exc)

    def open_project(self) -> None:
        try:
            PROJECTS.mkdir(parents=True, exist_ok=True)
            filename, _ = QFileDialog.getOpenFileName(
                self, "Open project", str(PROJECTS), f"ScanConverter projects (*{PROJECT_EXTENSION})"
            )
            if filename:
                self.load_project(read_project_file(Path(filename)))
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not open project", exc)

    def edit_metadata(self) -> None:
        if (self.project is None or self.worker is not None or self.spelling_worker is not None
                or self.unsaved):
            return
        project = self.project
        try:
            with core.connect(project) as db:
                metadata, revision = load_metadata(db)
            dialog = BookMetadataDialog(metadata, self)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot open book metadata", exc)
            return
        while dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                if self.project != project:
                    raise ValueError("The project changed. Copy your changes, then cancel and reopen metadata.")
                with core.connect(project) as db:
                    db.execute("BEGIN IMMEDIATE")
                    save_metadata(db, revision, dialog.values())
                self.status.setText("Book metadata saved.")
                return
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.error("Cannot save book metadata", exc)

    def export_book(self, format: str) -> None:
        if (self.project is None or self.book is None or self.unsaved or self.worker is not None
                or self.spelling_worker is not None):
            return
        try:
            self.flush_pending()
            project = self.project
            book, revision = self.book, self.revision
            if any(block.protected for block in book.blocks):
                raise ValueError("Resolve protected OCR markup before exporting the book.")
            metadata = None
            metadata_revision = 0
            identifier = ""
            if format == "epub":
                with core.connect(project) as db:
                    metadata, metadata_revision = load_metadata(db)
                validate_epub_metadata(metadata)
            approved = {dictionary_key(word) for word in book.dictionary}
            unresolved = sum(
                review.status in ("pending", "stale")
                and not (review.kind == "spelling" and review.status == "pending"
                         and dictionary_key(review.original) in approved)
                for review in book.reviews
            )
            warnings = []
            if unresolved:
                warnings.append(f"{unresolved} review issue(s) remain pending or stale.")
            text = book.text
            if format == "md" and (
                    any(run.bold or run.italic for run in book.runs)
                    or any(block.centered or (block.kind != "scene_break" and (
                        block.start == block.end or "\n" in text[block.start:block.end]
                    )) for block in book.blocks)
            ):
                warnings.append("Markdown uses HTML for some formatting or structure; "
                                "readers that disable HTML may not display it correctly.")
            if warnings and QMessageBox.question(
                    self, "Export with warnings?", "\n".join(warnings) + "\n\nExport the saved book anyway?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            labels = {"md": "Markdown", "docx": "Word document", "odt": "OpenDocument", "epub": "EPUB 3"}
            if format not in labels:
                raise ValueError("Unsupported export format.")
            with core.connect(project) as db:
                name = db.execute("SELECT value FROM metadata WHERE key = 'project_name'").fetchone()
                if name is None or not name["value"]:
                    raise ValueError("The project database is missing its project name.")
                basename = core.safe_project_filename(name["value"])
            directory = project / "exports"
            directory.mkdir(exist_ok=True)
            filename, _ = QFileDialog.getSaveFileName(
                self, "Export book", str(directory / f"{basename}.{format}"), f"{labels[format]} (*.{format})"
            )
            if not filename:
                return
            destination = Path(filename)
            if destination.suffix.casefold() != "." + format:
                destination = destination.with_name(destination.name + "." + format)
                if destination.exists() and QMessageBox.question(
                        self, "Replace existing file?", f"Replace {destination.name}?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                ) != QMessageBox.StandardButton.Yes:
                    return
            with core.connect(project) as db:
                if format == "epub":
                    db.execute("BEGIN IMMEDIATE")
                current, current_revision = load_document(db)
                if (self.project != project or self.unsaved or self.worker is not None
                        or self.spelling_worker is not None or self.book != book or self.revision != revision
                        or current != book or current_revision != revision):
                    raise ValueError("The book changed during export. Reopen the project and try again.")
                if format == "epub":
                    if metadata is None:
                        raise ValueError("Book metadata is unavailable for EPUB export.")
                    latest_metadata, latest_revision = load_metadata(db)
                    if metadata != latest_metadata or metadata_revision != latest_revision:
                        raise ValueError("The book metadata changed during export. Try again.")
                    identifier = metadata.identifier or generated_epub_identifier(db)
            if self.file_task_dialog_class is None:
                from app import FileTaskDialog
                self.file_task_dialog_class = FileTaskDialog
            if format == "epub":
                if metadata is None:
                    raise ValueError("Book metadata is unavailable for EPUB export.")
                task = lambda: export_epub(book, metadata, identifier, destination)
            else:
                task = lambda: export_document(book, project, destination, format)
            self.file_task_dialog_class(
                task, self,
                "Exporting book", f"Saving revision {revision} as {format.upper()}...",
            ).run_task()
            self.status.setText(f"Exported revision {revision} as {format.upper()}: {destination}")
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
            self.error("Export failed", exc)

    def load_project(self, project: Path) -> None:
        if self.spelling_worker is not None:
            raise ValueError("Wait for the issue recheck to finish before opening a project.")
        if self.unsaved:
            raise ValueError("Resolve or reload the unsaved text before opening another project.")
        self.flush_pending()
        with core.connect(project) as db:
            model = db.execute("SELECT value FROM metadata WHERE key = 'book_document_model'").fetchone()
            name = db.execute("SELECT value FROM metadata WHERE key = 'project_name'").fetchone()
            if model is None or model["value"] != "1":
                raise ValueError("This project predates the whole-book editor; migration is not available.")
            if name is None or not name["value"]:
                raise ValueError("The project database is incomplete.")
            core.project_source_path(project, db)
            initialized = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'book_document'"
            ).fetchone() is not None
            complete = db.execute("SELECT count(*) FROM pages WHERE status != 'complete'").fetchone()[0] == 0
            if initialized:
                db.execute("BEGIN IMMEDIATE")
                ensure_history_format(db)
            book_revision = load_document(db) if initialized else None
        switching_project = self.project != project
        self.project = project
        self.book = None
        self.projection = None
        self.unsaved = False
        self.following = True
        self.follow_timer.stop()
        self.scan_number = None
        if switching_project or book_revision is None:
            self.editor.clear()
            self.image.clear()
            self.image.setText("Source page")
            self.scan_label.setText("No scan selected")
            self.typing_style = None
            self.typing_cursor = None
            self.outline.clear()
            blocked = self.issues.blockSignals(True)
            try:
                self.issues.clear()
            finally:
                self.issues.blockSignals(blocked)
            self.outline_rows = []
            self.issue_rows = []
            self.pending_issue_rows = []
            self.boundary_status.clear()
            self.boundary_controls.hide()
        self.setWindowTitle(f"ScanConverter - {name['value']}")
        failed_pages = self.refresh_pages()
        if book_revision is not None:
            self.book, self.revision = book_revision
            self.render()
        elif complete:
            self.initialize(failed_pages)
        else:
            self.editor.clear()
            self.status.setText("Complete all selected pages before editing or reviewing the book."
                                + (" " + _failed_page_summary(failed_pages) if failed_pages else ""))
        self.update_controls()

    def initialize(self, failed_pages: Sequence[int] | None = None) -> None:
        if self.project is None or self.worker is not None:
            return
        try:
            if failed_pages is None:
                failed_pages = self.refresh_pages()
            self.book, self.revision = initialize_project(self.project)
            self.render()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.status.setText(f"Book initialization unavailable: {exc}"
                                + (" " + _failed_page_summary(failed_pages) if failed_pages else ""))
        self.update_controls()

    def refresh_pages(self) -> list[int]:
        if self.project is None:
            return []
        with core.connect(self.project) as db:
            rows = db.execute("SELECT number, status, error FROM pages ORDER BY number").fetchall()
        previous = self.scan_number
        self.pages.blockSignals(True)
        self.pages.clear()
        selected = -1
        for index, row in enumerate(rows):
            item = QListWidgetItem(f"{row['number']}: {row['status']}")
            item.setData(Qt.ItemDataRole.UserRole, row["number"])
            item.setData(Qt.ItemDataRole.UserRole + 1, row["status"])
            if row["error"]:
                item.setToolTip(row["error"])
            self.pages.addItem(item)
            if row["number"] == previous:
                selected = index
        if rows:
            self.pages.setCurrentRow(selected if selected >= 0 else 0)
        self.pages.blockSignals(False)
        self.update_page_error()
        if rows and (previous is None or selected < 0):
            self.show_scan(rows[0]["number"])
        return [row["number"] for row in rows if row["status"] == "failed"]

    def start_processing(self) -> None:
        if self.project is None or self.worker is not None or self.book is not None:
            return
        self.worker_error = self.worker_stderr = ""
        process = QProcess(self)
        self.worker = process
        process.setProgram(sys.executable)
        process.setArguments([str(core.ROOT / "worker.py"), str(self.project)])
        process.setWorkingDirectory(str(core.ROOT))
        process.readyReadStandardOutput.connect(self.worker_output)
        process.readyReadStandardError.connect(self.read_stderr)
        process.errorOccurred.connect(self.worker_failed)
        process.finished.connect(self.worker_finished)
        process.start()
        self.status.setText("Starting OCR and local LanguageTool...")
        self.update_controls()

    def worker_output(self) -> None:
        if self.worker is None:
            return
        while self.worker.canReadLine():
            line = bytes(self.worker.readLine()).decode("utf-8", errors="replace").strip()
            if not line.startswith("SC_EVENT "):
                continue
            try:
                event = json.loads(line[len("SC_EVENT "):])
            except json.JSONDecodeError as exc:
                self.worker_error = f"Invalid worker event: {exc}"
                self.status.setText(self.worker_error)
                continue
            if event.get("event") == "error":
                self.worker_error = str(event.get("message", "Unknown worker error"))
            elif event.get("event") == "processing":
                self.status.setText(f"Processing page {event.get('number')}...")
            elif event.get("event") == "page":
                self.refresh_pages()

    def read_stderr(self) -> None:
        if self.worker is not None:
            self.worker_stderr = (self.worker_stderr + bytes(self.worker.readAllStandardError()).decode(
                "utf-8", errors="replace"))[-12000:]

    def worker_failed(self, error: QProcess.ProcessError) -> None:
        if self.worker is not None and error == QProcess.ProcessError.FailedToStart:
            message = self.worker.errorString()
            self.worker = None
            failed_pages = self.refresh_pages()
            self.status.setText(f"Processing could not start: {message}"
                                + (" " + _failed_page_summary(failed_pages) if failed_pages else ""))
            self.update_controls()

    def worker_finished(self, exit_code: int, _: QProcess.ExitStatus) -> None:
        self.worker_output()
        self.read_stderr()
        self.worker = None
        failed_pages = self.refresh_pages()
        if exit_code:
            self.status.setText(f"Processing stopped: {self.worker_error or self.worker_stderr or exit_code}"
                                + (" " + _failed_page_summary(failed_pages) if failed_pages else ""))
        else:
            self.initialize(failed_pages)
        self.update_controls()

    def render(self, selection: tuple[int, int] | None = None) -> None:
        if self.book is None:
            return
        projection = _Projection(self.book)
        self.projection = None
        self.typing_style = None
        self.typing_cursor = None
        self.rendering = True
        self.editor.blockSignals(True)
        document = self.editor.document()
        layout_enabled = document.isLayoutEnabled()
        document.setLayoutEnabled(False)
        try:
            self.editor.setCurrentCharFormat(QTextCharFormat())
            self.editor.setPlainText(projection.text)
            if self.editor.toPlainText() != projection.text:
                self.editor.setReadOnly(True)
                raise ValueError("Qt cannot faithfully display this document; editing is unavailable.")
            offset = 0
            runs = self.book.runs
            index = 0
            while index < len(runs):
                run = runs[index]
                start = offset
                while index < len(runs) and (runs[index].bold, runs[index].italic) == (run.bold, run.italic):
                    offset += len(runs[index].text)
                    index += 1
                if not run.bold and not run.italic:
                    continue
                cursor = QTextCursor(self.editor.document())
                cursor.setPosition(projection.qt[projection.display_position(start)])
                cursor.setPosition(projection.qt[projection.display_position(offset)], QTextCursor.MoveMode.KeepAnchor)
                fmt = QTextCharFormat()
                fmt.setFontWeight(QFont.Weight.Bold if run.bold else QFont.Weight.Normal)
                fmt.setFontItalic(run.italic)
                cursor.mergeCharFormat(fmt)
            for block in self.book.blocks:
                level = heading_level(block.kind)
                if not level and block.kind != "quote" and not block.centered:
                    continue
                cursor = QTextCursor(self.editor.document())
                cursor.setPosition(projection.qt[projection.display_position(block.start)])
                cursor.setPosition(projection.qt[projection.display_position(block.end)], QTextCursor.MoveMode.KeepAnchor)
                fmt = QTextBlockFormat()
                fmt.setHeadingLevel(level or 0)
                fmt.setAlignment(Qt.AlignmentFlag.AlignHCenter if block.centered else Qt.AlignmentFlag.AlignLeft)
                if block.kind == "quote":
                    fmt.setLeftMargin(32)
                    fmt.setRightMargin(32)
                cursor.mergeBlockFormat(fmt)
                if level:
                    heading = QTextCharFormat()
                    heading.setFontWeight(QFont.Weight.Bold)
                    font = self.editor.font()
                    scale = (2.0, 1.5, 1.17, 1.0, 0.83, 0.67)[level - 1]
                    if font.pointSizeF() > 0:
                        heading.setFontPointSize(font.pointSizeF() * scale)
                    elif font.pixelSize() > 0:
                        heading.setProperty(QTextFormat.Property.FontPixelSize, max(1, round(font.pixelSize() * scale)))
                    else:
                        raise ValueError("The editor font size cannot be determined.")
                    cursor.mergeCharFormat(heading)
            # Formatting a freshly replaced large document can leave Qt's lazy layout stale.
            document.markContentsDirty(0, document.characterCount())
            if selection is not None:
                anchor, position = selection
                cursor = QTextCursor(self.editor.document())
                cursor.setPosition(projection.qt[projection.display_position(min(anchor, len(self.book.text)))])
                cursor.setPosition(projection.qt[projection.display_position(min(position, len(self.book.text)))],
                                   QTextCursor.MoveMode.KeepAnchor)
                self.editor.setTextCursor(cursor)
            self.projection = projection
        finally:
            document.setLayoutEnabled(layout_enabled)
            self.editor.blockSignals(False)
            self.rendering = False
            if self.projection is None:
                self.update_controls()
        self.finish_render()

    def finish_render(self) -> None:
        self.unsaved = False
        self.status.setText("Saving changes..." if self.pending_base is not None
                            else f"Saved. Revision {self.revision}.")
        self.refresh_book_lists()
        if self.following:
            self.follow_timer.start()
        self.update_controls()

    def update_rendered_styles(self, previous: BookText, selection: tuple[int, int]) -> bool:
        book, projection = self.book, self.projection
        if book is None or projection is None or previous.blocks != book.blocks or previous.text != book.text:
            return False

        changes = []
        old_index = new_index = old_start = new_start = 0
        while old_index < len(previous.runs) and new_index < len(book.runs):
            old, new = previous.runs[old_index], book.runs[new_index]
            old_end, new_end = old_start + len(old.text), new_start + len(new.text)
            start, end = max(old_start, new_start), min(old_end, new_end)
            if (old.bold, old.italic) != (new.bold, new.italic):
                if changes and changes[-1][1:] == (start, new.bold, new.italic):
                    changes[-1] = (changes[-1][0], end, new.bold, new.italic)
                else:
                    changes.append((start, end, new.bold, new.italic))
            if old_end == end:
                old_index += 1
                old_start = end
            if new_end == end:
                new_index += 1
                new_start = end

        self.typing_style = None
        self.typing_cursor = None
        self.rendering = True
        self.editor.blockSignals(True)
        try:
            headings = [block for block in book.blocks if heading_level(block.kind)]
            for start, end, bold, italic in changes:
                cursor = QTextCursor(self.editor.document())
                cursor.setPosition(projection.qt[projection.display_position(start)])
                cursor.setPosition(projection.qt[projection.display_position(end)], QTextCursor.MoveMode.KeepAnchor)
                fmt = QTextCharFormat()
                fmt.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
                fmt.setFontItalic(italic)
                cursor.mergeCharFormat(fmt)
                if not bold:
                    heading = QTextCharFormat()
                    heading.setFontWeight(QFont.Weight.Bold)
                    for block in headings:
                        if start < block.end and block.start < end:
                            cursor.setPosition(projection.qt[projection.display_position(max(start, block.start))])
                            cursor.setPosition(projection.qt[projection.display_position(min(end, block.end))],
                                               QTextCursor.MoveMode.KeepAnchor)
                            cursor.mergeCharFormat(heading)
            anchor, position = selection
            cursor = QTextCursor(self.editor.document())
            cursor.setPosition(projection.qt[projection.display_position(min(anchor, len(book.text)))])
            cursor.setPosition(projection.qt[projection.display_position(min(position, len(book.text)))],
                               QTextCursor.MoveMode.KeepAnchor)
            self.editor.setTextCursor(cursor)
        finally:
            self.editor.blockSignals(False)
            self.rendering = False
        self.finish_render()
        return True

    def update_rendered_text(self, previous: BookText, selection: tuple[int, int]) -> bool:
        book, projection = self.book, self.projection
        if book is None or projection is None or len(previous.blocks) != len(book.blocks):
            return False
        old_text, new_text = previous.text, book.text
        start, old_end, new_end = _changed_span(old_text, new_text)
        if old_text == new_text or "\n" in old_text[start:old_end] or "\n" in new_text[start:new_end]:
            return False
        matches = [index for index, block in enumerate(previous.blocks)
                   if block.kind != "scene_break" and block.start <= start <= old_end <= block.end]
        if len(matches) != 1:
            return False
        index = matches[0]
        block = previous.blocks[index]
        delta = new_end - old_end
        for position, (old, new) in enumerate(zip(previous.blocks, book.blocks)):
            shift = delta if position > index else 0
            expected_end = old.end + (delta if position >= index else 0)
            if ((old.id, old.kind, old.centered, old.start + shift, expected_end)
                    != (new.id, new.kind, new.centered, new.start, new.end)):
                return False

        # Include an existing character so Qt can preserve the insertion's or deletion's uniform format.
        if start == old_end or start == new_end:
            if start > block.start:
                start -= 1
            elif old_end < block.end:
                old_end += 1
                new_end += 1
            else:
                return False
        if any(start < scene <= old_end for scene in projection.scenes):
            return False

        def styles(document: BookText, first: int, last: int) -> list[tuple[int, bool, bool]]:
            result: list[tuple[int, bool, bool]] = []
            offset = 0
            for run in document.runs:
                end = offset + len(run.text)
                length = min(last, end) - max(first, offset)
                if length > 0:
                    if result and result[-1][1:] == (run.bold, run.italic):
                        count, bold, italic = result[-1]
                        result[-1] = (count + length, bold, italic)
                    else:
                        result.append((length, run.bold, run.italic))
                if end >= last:
                    break
                offset = end
            return result

        def shared(old_runs: tuple, new_runs: tuple, length: int) -> bool:
            # Identical run objects covering the range guarantee identical styles without a full scan.
            covered = index = 0
            limit = min(len(old_runs), len(new_runs))
            while covered < length and index < limit and old_runs[index] is new_runs[index]:
                covered += len(old_runs[index].text)
                index += 1
            return covered >= length

        old_style = styles(previous, start, old_end)
        new_style = styles(book, start, new_end)
        if (len(old_style) != 1 or len(new_style) != 1 or old_style[0][1:] != new_style[0][1:]
                or not (shared(previous.runs, book.runs, start)
                        or styles(previous, 0, start) == styles(book, 0, start))
                or not (shared(previous.runs[::-1], book.runs[::-1], len(old_text) - old_end)
                        or styles(previous, old_end, len(old_text)) == styles(book, new_end, len(new_text)))):
            return False

        updated_projection = _Projection(book)
        self.typing_style = None
        self.typing_cursor = None
        self.rendering = True
        self.editor.blockSignals(True)
        try:
            cursor = QTextCursor(self.editor.document())
            cursor.setPosition(projection.qt[projection.display_position(start)])
            cursor.setPosition(projection.qt[projection.display_position(old_end)], QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText(new_text[start:new_end], cursor.charFormat())
            if self.editor.toPlainText() != updated_projection.text:
                self.projection = None
                self.editor.setReadOnly(True)
                raise ValueError("Qt cannot faithfully display this document; editing is unavailable.")
            self.projection = updated_projection
            anchor, position = selection
            cursor.setPosition(updated_projection.qt[updated_projection.display_position(min(anchor, len(new_text)))])
            cursor.setPosition(updated_projection.qt[updated_projection.display_position(min(position, len(new_text)))],
                               QTextCursor.MoveMode.KeepAnchor)
            self.editor.setTextCursor(cursor)
        finally:
            self.editor.blockSignals(False)
            self.rendering = False
            if self.projection is None:
                self.update_controls()
        self.finish_render()
        return True

    def selection(self) -> tuple[int, int]:
        if self.projection is None:
            raise ValueError("The book is not ready.")
        cursor = self.editor.textCursor()
        return self.projection.selection(cursor.selectionStart(), cursor.selectionEnd())

    def join_previous_paragraph(self) -> bool:
        book, projection = self.book, self.projection
        if book is None or projection is None or self.unsaved:
            return False
        cursor = self.editor.textCursor()
        try:
            position, _ = projection.selection(cursor.position(), cursor.position())
        except ValueError:
            return False
        index = bisect_left(book.blocks, position, key=lambda block: block.start)
        if index == 0 or index >= len(book.blocks) or book.blocks[index].start != position:
            return False
        left, right = book.blocks[index - 1:index + 1]
        if book.text[left.end:right.start] != "\n\n":
            return False
        separator = (" " if left.end > left.start and right.start < right.end
                     and not book.text[left.end - 1].isspace() and not book.text[right.start].isspace() else "")
        try:
            bold, italic = self.typing_style or self.style_at(left.end)
            replace_text(book, left.end, right.start, separator, bold=bold, italic=italic)
        except ValueError as exc:
            self.status.setText(f"Cannot join paragraphs: {exc}")
            return True
        cursor.setPosition(projection.qt[projection.display_position(left.end)])
        fmt = cursor.charFormat()
        fmt.setFontWeight(QFont.Weight.Bold if bold or heading_level(left.kind) else QFont.Weight.Normal)
        fmt.setFontItalic(italic)
        cursor.setPosition(projection.qt[projection.display_position(right.start)], QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(separator, fmt)
        self.editor.setTextCursor(cursor)
        return True

    def text_changed(self) -> None:
        if self.rendering or self.book is None or self.projection is None:
            return
        old, new = self.projection.text, self.editor.toPlainText()
        if old == new:
            self.unsaved = False
            if self.pending_base is not None:
                self.status.setText("Saving changes...")
                self.save_timer.start()
            else:
                self.status.setText(f"Saved. Revision {self.revision}.")
            self.update_controls()
            return
        prefix, old_end, new_end = _changed_span(old, new)
        try:
            start, end = self.projection.selection(self.projection.qt[prefix], self.projection.qt[old_end])
            inserted = new[prefix:new_end]
            block_index = (bisect_right(self.book.blocks, start, key=lambda block: block.start)
                           if start == end and inserted else 0)
            if (0 < block_index < len(self.book.blocks)
                    and self.book.blocks[block_index - 1].end < start < self.book.blocks[block_index].start
                    and self.book.text[self.book.blocks[block_index - 1].end:
                                       self.book.blocks[block_index].start] == "\n\n"):
                replacement = "\n" + inserted + "\n"
                caret = start + 1 + len(inserted)
                bold, italic = self.typing_style or self.inserted_style(start, self.projection.qt[prefix], inserted)
                changed = replace_text(self.book, start, start, replacement, bold=bold, italic=italic)
                projected = _Projection(changed)
                expected = old[:prefix - 1] + "\n\n" + inserted + old[prefix - 1:]
                if projected.text != expected:
                    raise ValueError("This edit cannot be represented without changing structure.")
                typing_style = self.typing_style
                vertical_scroll = self.editor.verticalScrollBar().value()
                horizontal_scroll = self.editor.horizontalScrollBar().value()
                self.save(changed)
                try:
                    self.render((caret, caret))
                except (OSError, ValueError, sqlite3.Error) as exc:
                    self.unsaved = True
                    self.status.setText(f"The change was saved, but could not be displayed: {exc} "
                                        "Reload the saved book.")
                    self.update_controls()
                    return
                self.typing_style = typing_style
                if typing_style is not None:
                    self.typing_cursor = self.editor.textCursor().position()
                self.editor.verticalScrollBar().setValue(vertical_scroll)
                self.editor.horizontalScrollBar().setValue(horizontal_scroll)
                return
            refresh_heading_layout = (
                ("\n\n" in old[prefix:old_end] or "\n\n" in new[prefix:new_end])
                and any(heading_level(block.kind) and block.start <= end and start <= block.end + 2
                        for block in self.book.blocks)
            )
            bold, italic = self.typing_style or self.inserted_style(start, self.projection.qt[prefix], inserted)
            changed = replace_text(self.book, start, end, new[prefix:new_end], bold=bold, italic=italic)
            projected = _Projection(changed)
            if projected.text != new:
                raise ValueError("This edit cannot be represented without changing structure.")
            if self.pending_base is None:
                self.pending_base = self.book
            self.book = changed
            self.save_timer.start()
            self.projection = projected
            if self.typing_style is not None:
                self.typing_cursor = projected.qt[new_end]
            self.unsaved = False
            self.status.setText("Saving changes...")
            self.lists_timer.start()
            if refresh_heading_layout:
                QTimer.singleShot(0, self.refresh_heading_layout)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.unsaved = True
            self.status.setText(f"Unsaved text: {exc} Correct it or reload the saved book; the buffer is retained.")
        self.update_controls()

    def refresh_heading_layout(self) -> None:
        if self.book is None or self.projection is None or self.unsaved:
            return
        try:
            self.render(self.selection())
        except ValueError as exc:
            self.error("Cannot refresh heading formatting", exc)

    def inserted_style(self, start: int, qt_start: int, inserted: str) -> tuple[bool, bool]:
        # Qt picks the inserted text's format itself (e.g. from the following character at a
        # block start), so store what the editor actually displays.
        newlines = len(inserted) - len(inserted.lstrip("\n"))
        if newlines == len(inserted):
            return self.style_at(start)
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(qt_start + newlines)
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        fmt = cursor.charFormat()
        # Headings always display bold, so the stored weight cannot be read from the editor.
        bold = self.style_at(start)[0] if cursor.blockFormat().headingLevel() else fmt.font().bold()
        return bold, fmt.fontItalic()

    def style_at(self, position: int, *, prefer_previous: bool = True) -> tuple[bool, bool]:
        if self.book is None:
            return False, False
        offset = 0
        for run in self.book.runs:
            if position < offset + len(run.text) or (prefer_previous and position == offset + len(run.text)):
                return run.bold, run.italic
            offset += len(run.text)
        return False, False

    def flush_pending(self) -> None:
        if self.pending_base is None:
            return
        try:
            if self.project is None or self.book is None:
                raise ValueError("The book is not ready.")
            with core.connect(self.project) as db:
                db.execute("BEGIN IMMEDIATE")
                revision = save_document(db, self.revision, self.book, expected_book=self.pending_base)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.save_timer.stop()
            self.unsaved = True
            self.status.setText(f"Unsaved text: {exc} Correct it or reload the saved book; the buffer is retained.")
            self.update_controls()
            raise
        self.revision = revision
        self.pending_base = None
        self.save_timer.stop()
        if self.unsaved and self.projection is not None and self.editor.toPlainText() == self.projection.text:
            self.unsaved = False
            self.status.setText(f"Saved. Revision {self.revision}.")
            self.update_controls()

    def save_pending(self) -> None:
        try:
            self.flush_pending()
            if not self.unsaved:
                self.status.setText(f"Saved. Revision {self.revision}.")
        except (OSError, ValueError, sqlite3.Error):
            return
        self.update_controls()

    def save(self, changed: BookText) -> None:
        if self.project is None or self.book is None:
            raise ValueError("The book is not ready.")
        if self.spelling_worker is not None:
            raise ValueError("Wait for the issue recheck to finish before changing the book.")
        self.flush_pending()
        with core.connect(self.project) as db:
            db.execute("BEGIN IMMEDIATE")
            revision = save_document(db, self.revision, changed, expected_book=self.book)
        self.book, self.revision = changed, revision

    def command(self, changed: BookText, selection: tuple[int, int] | None = None) -> None:
        if self.unsaved:
            raise ValueError("Resolve or reload the unsaved text first.")
        if selection is None and self.projection is not None:
            # Redrawing replaces the Qt document; keep the reader's place unless told otherwise.
            selection = self.selection()
        previous = self.book
        self.save(changed)
        try:
            if (previous is None or selection is None
                    or not (self.update_rendered_styles(previous, selection)
                            or self.update_rendered_text(previous, selection))):
                self.render(selection)
        except ValueError as exc:
            raise ValueError(f"The change was saved, but the book could not be displayed: {exc}") from exc

    def history(self, undo: bool) -> None:
        if self.project is None or self.book is None or self.unsaved or self.spelling_worker is not None:
            return
        try:
            self.flush_pending()
            previous_text = self.book.text
            selection = None
            if self.projection is not None:
                cursor = self.editor.textCursor()
                selection = tuple(
                    self.projection.model_position(self.projection.python_position(position))
                    for position in (cursor.anchor(), cursor.position())
                )
            vertical_scroll = self.editor.verticalScrollBar().value()
            horizontal_scroll = self.editor.horizontalScrollBar().value()
            with core.connect(self.project) as db:
                db.execute("BEGIN IMMEDIATE")
                book, revision = move_history(db, self.revision, undo=undo, current=self.book)
            previous = self.book
            if selection is not None:
                start, old_end, new_end = _changed_span(previous_text, book.text)

                def remap(position: int) -> int:
                    if position < start:
                        return position
                    if position >= old_end:
                        return position + new_end - old_end
                    return start + min(position - start, new_end - start)

                selection = (remap(selection[0]), remap(selection[1]))
            self.book, self.revision = book, revision
            # Local undo/redo updates the displayed text in place; structural changes redraw.
            if (selection is None
                    or not (self.update_rendered_styles(previous, selection)
                            or self.update_rendered_text(previous, selection))):
                self.render(selection)
            self.editor.verticalScrollBar().setValue(vertical_scroll)
            self.editor.horizontalScrollBar().setValue(horizontal_scroll)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot undo" if undo else "Cannot redo", exc)

    def reload_saved(self) -> None:
        if self.project is None or not self.unsaved or self.spelling_worker is not None:
            return
        if QMessageBox.question(self, "Discard unsaved text?", "Reload the saved book and discard this buffer?") \
                != QMessageBox.StandardButton.Yes:
            return
        try:
            with core.connect(self.project) as db:
                book, revision = load_document(db)
            self.save_timer.stop()
            self.pending_base = None
            self.book, self.revision = book, revision
            self.render()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot reload book", exc)

    def current_block(self):
        if self.book is None:
            raise ValueError("The book is not ready.")
        start, _ = self.selection()
        block = next((block for block in self.book.blocks if block.start <= start <= block.end), None)
        if block is None:
            raise ValueError("Place the cursor inside a paragraph.")
        return block

    def toggle_style(self, kind: str) -> None:
        if self.book is None or self.unsaved or self.spelling_worker is not None:
            return
        try:
            start, end = self.selection()
            current_bold, current_italic = self.typing_style or self.style_at(
                start, prefer_previous=start == end
            )
            if start == end:
                self.typing_style = (not current_bold, current_italic) if kind == "bold" \
                    else (current_bold, not current_italic)
                self.typing_cursor = self.editor.textCursor().position()
                fmt = QTextCharFormat()
                is_heading = heading_level(self.current_block().kind) is not None
                fmt.setFontWeight(QFont.Weight.Bold if is_heading or self.typing_style[0] else QFont.Weight.Normal)
                fmt.setFontItalic(self.typing_style[1])
                self.editor.mergeCurrentCharFormat(fmt)
                self.status.setText(f"Typing style: {'bold ' if self.typing_style[0] else ''}"
                                    f"{'italic' if self.typing_style[1] else 'normal'}.")
                return
            changed = (set_style(self.book, start, end, bold=not current_bold) if kind == "bold"
                       else set_style(self.book, start, end, italic=not current_italic))
            self.command(changed, (start, end))
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot change formatting", exc)

    def change_kind(self, kind: BlockKind) -> None:
        if self.book is None or self.unsaved:
            return
        try:
            block = self.current_block()
            if block.protected and kind in ("part", "chapter", "section"):
                self.command(classify_protected_heading(self.book, block.id, kind), (block.start, block.start))
            else:
                self.command(set_block_kind(self.book, block.id, kind), self.selection())
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot change structure", exc)

    def center_block(self) -> None:
        if self.book is None or self.unsaved:
            return
        try:
            block = self.current_block()
            self.command(set_block_alignment(self.book, block.id, centered=not block.centered), self.selection())
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot change alignment", exc)

    def change_scene(self) -> None:
        if self.book is None or self.unsaved:
            return
        try:
            start, end = self.selection()
            if start != end:
                raise ValueError("Place the cursor at the scene break without selecting text.")
            scene = next((block for block in self.book.blocks if block.kind == "scene_break"
                          and block.start == start), None)
            changed = remove_scene_break(self.book, scene.id) if scene else insert_scene_break(self.book, start)
            self.command(changed, (start, start))
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot change scene break", exc)

    def refresh_deferred_lists(self) -> None:
        self.refresh_book_lists()
        self.update_controls()

    def ensure_book_lists(self) -> None:
        if self.lists_timer.isActive():
            self.refresh_book_lists()

    def refresh_book_lists(self) -> None:
        self.lists_timer.stop()
        book = self.book
        if book is None:
            return
        text = book.text
        outline_rows = [(block.id, f"{block.kind.title()}: {text[block.start:block.end]}", block.start)
                        for block in book.blocks if block.kind in ("part", "chapter", "section")]
        if [row[0] for row in outline_rows] != [row[0] for row in self.outline_rows]:
            self.outline.clear()
            for _, label, position in outline_rows:
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, position)
                self.outline.addItem(item)
        else:
            for index, (old, new) in enumerate(zip(self.outline_rows, outline_rows)):
                if old[1] != new[1]:
                    self.outline.item(index).setText(new[1])
                if old[2] != new[2]:
                    self.outline.item(index).setData(Qt.ItemDataRole.UserRole, new[2])
        self.outline_rows = outline_rows

        approved = {dictionary_key(word) for word in book.dictionary}
        boundaries: dict[str, tuple[int | None, int | None, str]] = {}

        def issue_position(review: Review) -> tuple[bool, int]:
            position = review.start
            if review.kind == "boundary":
                try:
                    position, end = paragraph_boundary_range(book, review)
                    boundaries[review.id] = (position, end, "")
                except ValueError as exc:
                    position = None
                    boundaries[review.id] = (None, None, str(exc))
            return position is None, position if position is not None else 0

        issue_rows = []
        for review in sorted(book.reviews, key=issue_position):
            if review.status == "accepted" and review.kind == "unsupported":
                continue
            if review.kind == "spelling" and review.status == "pending" \
                    and dictionary_key(review.original) in approved:
                continue
            description = review.original.replace("\n", " ")[:100]
            reason = ""
            location = ""
            mapped = review.start is not None
            if review.kind == "unsupported":
                reason = dict(review.details).get("reason", "Unsupported markup")
                preview = " ".join(review.original.split())
                pages = sorted({source.page for source in review.sources})
                if pages:
                    page_numbers = ", ".join(str(page) for page in pages[:3])
                    if len(pages) > 3:
                        page_numbers += f", +{len(pages) - 3}"
                    location = f"Page{'s' if len(pages) > 1 else ''} {page_numbers}"
                description = (f"[{location}] " if location else "") + preview[:100]
                description += ("..." if len(preview) > 100 else "") + f" - {reason}"
            elif review.replacement is not None:
                description += f" -> {review.replacement}"
            if review.kind == "boundary":
                try:
                    left, right = boundary_pages(review)
                    start, end, error = boundaries[review.id]
                    if start is None or end is None:
                        raise ValueError(error)
                    preview = f"{text[max(0, start - 45):start]} | {text[end:end + 45]}"
                    decision = f" ({review.replacement})" if review.status == "accepted" else ""
                    description = f"[Pages {left}-{right}]{decision} {' '.join(preview.split())}"
                    mapped = True
                except ValueError as exc:
                    reason = str(exc)
            suffix = " (unmapped)" if not mapped else ""
            label = f"[{review.status}] {review.kind}: {description}{suffix}"
            tooltip = ""
            if review.kind == "boundary":
                explanation = reason or dict(review.details).get("reason", "")
                tooltip = review.original + (f"\n{explanation}" if explanation else "")
            if review.kind == "unsupported":
                original = review.original[:1000] + ("..." if len(review.original) > 1000 else "")
                heading = f"{location} - {reason}" if location else reason
                tooltip = f"<p>{html.escape(heading)}</p><p>{html.escape(original).replace(chr(10), '<br>')}</p>"
            issue_rows.append((review.id, label, tooltip, review.status == "pending"))

        if [row[0] for row in issue_rows] != [row[0] for row in self.issue_rows]:
            selected = self.issues.currentItem()
            selected_id = selected.data(Qt.ItemDataRole.UserRole) if selected else None
            blocked = self.issues.blockSignals(True)
            try:
                self.issues.clear()
                for identifier, label, tooltip, _ in issue_rows:
                    item = QListWidgetItem(label)
                    item.setData(Qt.ItemDataRole.UserRole, identifier)
                    item.setToolTip(tooltip)
                    self.issues.addItem(item)
                    if identifier == selected_id:
                        self.issues.setCurrentItem(item)
            finally:
                self.issues.blockSignals(blocked)
        else:
            for index, (old, new) in enumerate(zip(self.issue_rows, issue_rows)):
                if old[1] != new[1]:
                    self.issues.item(index).setText(new[1])
                if old[2] != new[2]:
                    self.issues.item(index).setToolTip(new[2])
        self.issue_rows = issue_rows
        self.pending_issue_rows = [index for index, row in enumerate(issue_rows) if row[3]]

    def current_issue(self) -> Review | None:
        item = self.issues.currentItem()
        if item is None or self.book is None:
            return None
        identifier = item.data(Qt.ItemDataRole.UserRole)
        return next((review for review in self.book.reviews if review.id == identifier), None)

    def issue_selected(self) -> None:
        review = self.current_issue()
        if review:
            boundary_page = None
            mapped = review.start is not None and review.end is not None
            if review.kind == "boundary" and self.book is not None:
                try:
                    _, boundary_page = boundary_pages(review)
                    start, end = paragraph_boundary_range(self.book, review)
                    self.go_to_range(start, end)
                    mapped = True
                except ValueError as exc:
                    self.status.setText(f"Boundary needs manual review: {exc}")
            elif review.start is not None and review.end is not None:
                self.go_to_range(review.start, review.end)
            self.following = True
            self.follow_timer.stop()
            pages = {source.page for source in review.sources}
            if boundary_page is not None:
                self.show_scan(boundary_page)
                if self.scan_number == boundary_page:
                    self.scan_label.setText(f"Page {boundary_page} (right side of boundary)")
            elif len(pages) == 1:
                number = next(iter(pages))
                self.show_scan(number)
                if self.scan_number == number:
                    self.scan_label.setText(f"Page {number}")
            elif mapped:
                self.update_follow_scan()
            else:
                self.scan_label.setText("No unique source page")
        self.update_controls()

    def select_next_issue(self) -> None:
        self.ensure_book_lists()
        if self.pending_issue_rows:
            index = bisect_right(self.pending_issue_rows, self.issues.currentRow())
            row = self.pending_issue_rows[index % len(self.pending_issue_rows)]
            if row == self.issues.currentRow():
                self.issue_selected()
            else:
                self.issues.setCurrentRow(row)

    def go_to_outline(self, item: QListWidgetItem) -> None:
        row = self.outline.row(item)
        if self.lists_timer.isActive() and 0 <= row < len(self.outline_rows):
            # Typing since the last refresh may have moved the heading; look it up in the current book.
            identifier = self.outline_rows[row][0]
            self.ensure_book_lists()
            block = next((block for block in self.book.blocks if block.id == identifier), None) if self.book else None
            if block is not None:
                self.go_to_range(block.start, block.start)
            return
        position = item.data(Qt.ItemDataRole.UserRole)
        self.go_to_range(position, position)

    def go_to_range(self, start: int, end: int) -> None:
        if self.projection is None:
            return
        cursor = self.editor.textCursor()
        cursor.setPosition(self.projection.qt[self.projection.display_position(start)])
        cursor.setPosition(self.projection.qt[self.projection.display_position(end)], QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        self.editor.ensureCursorVisible()

    def decide(self, decision: str) -> None:
        review = self.current_issue()
        if self.book is None or review is None or self.unsaved:
            return
        try:
            boundary = review.kind == "boundary"
            if boundary:
                join = boundary_word_join(self.book, review)
                active = join
                if join is not None and (join.status == "stale" or join.start is None or join.end is None):
                    active = remap_word_join(self.book, join)
                if active is None or active.status == "rejected":
                    if decision != "accepted":
                        raise ValueError("Use Continue paragraph or Separate paragraphs for this boundary.")
                    self.command(resolve_boundary_manually(self.book, review.id))
                    self.select_next_issue()
                    return
                review = join
            commands = {
                "spelling": set_review_decision, "removal": set_removal_decision,
                "join": set_join_decision, "chapter": set_chapter_decision,
            }
            if review.kind not in commands:
                raise ValueError("This review type cannot be changed automatically.")
            self.command(commands[review.kind](self.book, review.id, decision))
            self.select_next_issue()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot apply review decision", exc)

    def change_paragraph(self, decision: str) -> None:
        review = self.current_issue()
        if self.book is None or review is None or self.unsaved:
            return
        try:
            if decision not in ("continue", "separate"):
                raise ValueError("Invalid paragraph-boundary decision.")
            changed = set_paragraph_decision(self.book, review.id, decision)
            start, end = paragraph_boundary_range(changed, next(
                item for item in changed.reviews if item.id == review.id
            ))
            self.command(changed, (start, end))
            if self.pending_issue_rows:
                self.select_next_issue()
            else:
                self.issue_selected()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot change paragraph boundary", exc)

    def custom_correction(self) -> None:
        review = self.current_issue()
        if self.book is None or review is None or self.unsaved:
            return
        value, ok = QInputDialog.getText(self, "Custom correction", "Replacement:",
                                         text=review.original)
        if ok:
            try:
                self.command(set_review_replacement(self.book, review.id, value))
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.error("Cannot set correction", exc)

    def mark_word_correct(self) -> None:
        self.ensure_book_lists()
        review = self.current_issue()
        if self.book is None or review is None or self.unsaved:
            return
        try:
            current_row = self.issues.currentRow()
            split = bisect_right(self.pending_issue_rows, current_row)
            rows = self.pending_issue_rows[split:] + self.pending_issue_rows[:split]
            candidates = [self.issues.item(row).data(Qt.ItemDataRole.UserRole) for row in rows]
            self.command(set_dictionary(self.book, [*self.book.dictionary, review.original]), self.selection())
            pending = {self.issues.item(row).data(Qt.ItemDataRole.UserRole): row
                       for row in self.pending_issue_rows}
            for identifier in candidates:
                if identifier in pending:
                    self.issues.setCurrentRow(pending[identifier])
                    break
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot add dictionary word", exc)

    def edit_dictionary(self) -> None:
        if self.book is None or self.unsaved:
            return
        text, ok = QInputDialog.getMultiLineText(
            self, "Project dictionary", "Enter one correct word or name per line.", "\n".join(self.book.dictionary)
        )
        if ok:
            try:
                self.command(set_dictionary(self.book, text.splitlines()))
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.error("Cannot save dictionary", exc)

    def start_recheck(self) -> None:
        if (self.book is None or self.projection is None or self.unsaved or self.worker is not None
                or self.spelling_worker is not None):
            return
        try:
            self.flush_pending()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.unsaved = True
            self.status.setText(f"Unsaved text: {exc} Reload the saved book; the buffer is retained.")
            self.update_controls()
            return
        if self.project is None:
            return
        worker = _ReviewThread(self.project, self.book, self.revision, self)
        self.spelling_worker = worker
        worker.finished.connect(self.finish_recheck)
        self.status.setText("Rechecking the saved book and OCR evidence; editing and review actions are disabled.")
        self.update_controls()
        worker.start()

    def finish_recheck(self) -> None:
        worker = self.spelling_worker
        if worker is None:
            return
        self.spelling_worker = None
        if worker.result is None:
            self.status.setText(f"Issue recheck failed: {worker.error or 'No result was returned.'}")
        elif self.unsaved or self.revision != worker.revision or self.book != worker.book:
            self.status.setText("The book changed during issue recheck; results were discarded.")
        else:
            try:
                old_ids = {review.id for review in worker.book.reviews}
                new_ids = {review.id for review in worker.result.reviews}
                self.command(worker.result)
                protected = sum(block.protected for block in worker.result.blocks)
                self.status.setText(f"Issue recheck complete; "
                                    f"{len(new_ids - old_ids)} new findings; "
                                    f"{len(old_ids - new_ids)} obsolete issues removed."
                                    + (f" {protected} protected block(s) were not spellchecked."
                                       if protected else ""))
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.status.setText(f"Issue recheck could not be saved: {exc}")
        worker.deleteLater()
        self.update_controls()

    def keep_literal(self) -> None:
        review = self.current_issue()
        if self.book is None or review is None or self.unsaved:
            return
        try:
            self.command(resolve_as_literal(self.book, review.id))
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Cannot resolve markup", exc)

    def cursor_changed(self) -> None:
        if self.rendering or self.book is None or self.projection is None or self.unsaved:
            return
        if self.editor.toPlainText() != self.projection.text:
            return
        cursor = self.editor.textCursor()
        if cursor.hasSelection() or cursor.position() != self.typing_cursor:
            self.typing_style = None
            self.typing_cursor = None
        if not self.following:
            return
        self.follow_timer.start()

    def update_follow_scan(self) -> None:
        if not self.following or self.book is None or self.projection is None or self.unsaved:
            return
        try:
            position, _ = self.selection()
            offset = 0
            for run in self.book.runs:
                if offset <= position < offset + len(run.text):
                    pages = {source.page for source in run.sources}
                    if len(pages) == 1:
                        self.show_scan(next(iter(pages)))
                        self.scan_label.setText(f"Page {self.scan_number}"
                                                + ("" if run.exact_source else " (approximate source)"))
                    elif not pages:
                        markers = [marker for marker in self.book.markers if marker.position <= position]
                        if markers:
                            latest = markers[-1].position
                            matches = [marker for marker in markers if marker.position == latest]
                            if len(matches) == 1:
                                self.show_scan(matches[0].page)
                                self.scan_label.setText(f"Page {self.scan_number} (approximate marker)")
                                return
                        self.scan_label.setText("No unique source page")
                    else:
                        self.scan_label.setText("No unique source page")
                    return
                offset += len(run.text)
            self.scan_label.setText("No unique source page")
        except ValueError as exc:
            self.scan_label.setText(str(exc))

    def page_selected(self, current: QListWidgetItem | None, _: QListWidgetItem | None) -> None:
        self.update_page_error()
        if current is not None:
            self.following = False
            self.follow_timer.stop()
            self.show_scan(current.data(Qt.ItemDataRole.UserRole))

    def update_page_error(self) -> None:
        item = self.pages.currentItem()
        if item is None or item.data(Qt.ItemDataRole.UserRole + 1) != "failed":
            self.page_error.clear()
            self.page_error.hide()
            return
        message = item.toolTip() or "No error details were saved."
        self.page_error.setPlainText(f"Page {item.data(Qt.ItemDataRole.UserRole)}: {message}")
        self.page_error.show()

    def show_scan(self, number: int) -> None:
        if self.project is None:
            return
        if number == self.scan_number:
            return
        try:
            with core.connect(self.project) as db:
                page = db.execute("SELECT entry FROM pages WHERE number = ?", (number,)).fetchone()
            if page is None:
                raise ValueError(f"Page {number} is missing.")
            image = core.page_image(self.project, page["entry"])
            image.thumbnail((1000, 1600))
            data = io.BytesIO()
            image.save(data, format="PNG")
            pixmap = QPixmap()
            if not pixmap.loadFromData(data.getvalue()):
                raise ValueError("Could not display the source image.")
            self.image.setPixmap(pixmap)
            self.scan_number = number
            self.scan_label.setText(f"Page {number}" + ("" if self.following else " (manual)"))
            self.pages.blockSignals(True)
            for index in range(self.pages.count()):
                if self.pages.item(index).data(Qt.ItemDataRole.UserRole) == number:
                    self.pages.setCurrentRow(index)
                    break
            self.pages.blockSignals(False)
            self.update_page_error()
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
            self.image.setText(f"Could not display source page: {exc}")

    def browse(self, direction: int) -> None:
        row = self.pages.currentRow() + direction
        if 0 <= row < self.pages.count():
            self.following = False
            self.follow_timer.stop()
            self.pages.setCurrentRow(row)

    def follow_text(self) -> None:
        self.following = True
        self.follow_timer.stop()
        self.update_follow_scan()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.spelling_worker is not None:
            QMessageBox.warning(self, "Issue recheck running", "Wait for the local issue recheck to finish.")
            event.ignore()
            return
        try:
            self.flush_pending()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.unsaved = True
            self.status.setText(f"Unsaved text: {exc} The buffer is retained.")
            self.update_controls()
        if self.unsaved and QMessageBox.question(
            self, "Discard unsaved text?", "Discard the unsaved editor buffer and close?"
        ) != QMessageBox.StandardButton.Yes:
            event.ignore()
            return
        if self.worker is not None:
            if QMessageBox.question(self, "Stop processing?", "Stop OCR? Completed pages are saved.") \
                    != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            worker = self.worker
            worker.kill()
            worker.waitForFinished(5000)
        event.accept()
