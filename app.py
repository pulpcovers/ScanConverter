import io
import json
import sqlite3
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QModelIndex, QProcess, QThread, Qt
from PySide6.QtGui import (
    QColor, QCloseEvent, QKeySequence, QPainter, QPalette, QPixmap, QShortcut, QTextCursor, QTextFormat,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QStyle,
    QStyledItemDelegate, QStyleOptionViewItem, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from core import (
    ROOT, Inventory, add_chapter, automatic_paragraph_boundary, backfill_reviewable_boundaries,
    chapter_position, connect, create_project, dictionary_key, dictionary_words,
    ensure_chapter_tables, ensure_join_table, ensure_page_edit_tables, ensure_suggestion_originals,
    ensure_spelling_tables,
    detected_first_line_indent, inspect_source, join_is_current, page_image, page_text, paragraph_boundary_current,
    paragraph_continue_problem, preview_book, project_source_path, require_legacy_editing, reviewed_text,
    remove_chapter, rename_chapter, safe_project_filename, save_dictionary, save_page_edit,
    set_chapter_decision, set_custom_correction, set_decision, set_paragraph_decision,
    save_book_markdown, set_join_decision, splits_apostrophe_word, undo_page_edit,
)
from book_exports import export_book
from project_files import PROJECTS, PROJECT_EXTENSION, create_project_file, read_project_file

CHAPTER_BACKGROUND = QColor("#fff2a8")
CHAPTER_FOREGROUND = QColor("#302600")


@dataclass(frozen=True, order=True)
class ReviewIssue:
    page: int
    position: int
    kind: str
    key: int
    pending: bool = field(default=False, compare=False)


def collect_review_issues(db: sqlite3.Connection) -> list[ReviewIssue]:
    issues = []
    approved_words = dictionary_words(db)
    suggestions = db.execute(
        "SELECT s.id, s.page_number, s.start, s.end, s.status, s.original, s.replacement, p.raw_text "
        "FROM suggestions s JOIN pages p ON p.number = s.page_number "
        "WHERE (s.status = 'pending' OR (s.status = 'accepted' AND s.replacement != '')) "
        "AND NOT EXISTS (SELECT 1 FROM page_edit_changes e WHERE e.suggestion_id = s.id)"
    )
    for item in suggestions:
        if item["status"] == "pending":
            if not (item["replacement"] and dictionary_key(item["original"]) in approved_words):
                issues.append(ReviewIssue(item["page_number"], item["start"], "suggestion", item["id"], True))
        else:
            if item["raw_text"] is None:
                raise ValueError("An accepted suggestion has no original OCR text.")
            if splits_apostrophe_word(item["raw_text"], item["start"], item["end"]):
                issues.append(ReviewIssue(item["page_number"], item["start"], "suggestion", item["id"]))
    for join in db.execute("SELECT * FROM page_joins").fetchall():
        if join["status"] == "pending" or (join["status"] == "accepted" and not join_is_current(db, join)):
            issues.append(ReviewIssue(join["left_page"], sys.maxsize, "join", join["left_page"],
                                      join["status"] == "pending"))
    return sorted(issues)


class ReviewItemDelegate(QStyledItemDelegate):
    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        item_option = QStyleOptionViewItem(option)
        self.initStyleOption(item_option, index)
        item_option.text = ""
        widget = item_option.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, item_option, painter, widget)


class Preflight(QDialog):
    def __init__(self, inventory: Inventory, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Confirm page order and range")
        self.resize(700, 550)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"{len(inventory.pages)} pages; {len(inventory.ignored)} ignored entries."))
        listing = QTextEdit()
        listing.setReadOnly(True)
        listing.setPlainText(
            "\n".join(f"{n}. {name}" for n, name in enumerate(inventory.pages, 1))
            + ("\n\nIgnored entries:\n" + "\n".join(inventory.ignored) if inventory.ignored else "")
        )
        layout.addWidget(listing)
        form = QFormLayout()
        self.first = QSpinBox()
        self.last = QSpinBox()
        for box in (self.first, self.last):
            box.setRange(1, len(inventory.pages))
        self.last.setValue(len(inventory.pages))
        form.addRow("First page", self.first)
        form.addRow("Last page", self.last)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class FileTask(QThread):
    def __init__(self, task: Callable[[], Path], parent: QWidget) -> None:
        super().__init__(parent)
        self.task = task
        self.result: Path | None = None
        self.error = ""

    def run(self) -> None:
        try:
            self.result = self.task()
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
            self.error = str(exc)


class FileTaskDialog(QDialog):
    def __init__(self, task: Callable[[], Path], parent: QWidget, title: str, message: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        layout = QVBoxLayout(self)
        label = QLabel(message)
        label.setWordWrap(True)
        layout.addWidget(label)
        progress = QProgressBar()
        progress.setRange(0, 0)
        layout.addWidget(progress)
        self.task = FileTask(task, self)
        self.task.finished.connect(self.accept)

    def reject(self) -> None:
        if not self.task.isRunning():
            super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.task.isRunning():
            event.ignore()
        else:
            super().closeEvent(event)

    def run_task(self) -> Path:
        self.task.start()
        self.exec()
        self.task.wait()
        if self.task.result is None:
            raise ValueError(self.task.error or "The file operation did not produce a result.")
        return self.task.result


class Window(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("ScanConverter - book review")
        self.resize(1400, 850)
        self.project: Path | None = None
        self.worker: QProcess | None = None
        self.worker_error = ""
        self.stderr = ""
        self.rechecking = False
        self.closing = False
        self.review_issues: list[ReviewIssue] = []
        self.chapter_issues: list[tuple[int, int]] = []
        self.pending_chapters: list[tuple[int, int]] = []
        self.editing_page: int | None = None
        self.edit_original = ""
        self.page_complete = False
        self.page_has_edit = False
        self.book_complete = False

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        toolbar = QHBoxLayout()
        self.new_button = QPushButton("Import")
        import_menu = QMenu(self.new_button)
        self.import_file_action = import_menu.addAction("PDF / CBZ / ZIP / RAR / CBR...")
        self.import_folder_action = import_menu.addAction("Image folder...")
        self.new_button.setMenu(import_menu)
        self.open_button = QPushButton("Open project")
        self.process_button = QPushButton("Process / retry pages")
        self.recheck_button = QPushButton("Recheck spelling")
        self.dictionary_button = QPushButton("Project dictionary...")
        for button in (self.new_button, self.open_button, self.process_button,
                       self.recheck_button, self.dictionary_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        self.export_button = QPushButton("Export")
        export_menu = QMenu(self.export_button)
        for format, label in (("md", "Markdown (.md)..."), ("docx", "Word document (.docx)..."),
                              ("odt", "OpenDocument (.odt)...")):
            action = export_menu.addAction(label)
            action.triggered.connect(lambda checked=False, format=format: self.export_document(format))
        self.export_button.setMenu(export_menu)
        toolbar.addWidget(self.export_button)
        layout.addLayout(toolbar)
        self.status = QLabel("Import a book or image folder, or open an existing project.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        splitter = QSplitter()
        layout.addWidget(splitter, 1)
        self.pages = QListWidget()
        self.pages.setMinimumWidth(210)
        splitter.addWidget(self.pages)
        image_panel = QScrollArea()
        image_panel.setWidgetResizable(True)
        self.image = QLabel("Source page")
        self.image.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        image_panel.setWidget(self.image)
        splitter.addWidget(image_panel)
        workspace = QWidget()
        workspace_layout = QVBoxLayout(workspace)
        self.text_header = QWidget()
        text_header = QHBoxLayout(self.text_header)
        text_header.setContentsMargins(0, 0, 0, 0)
        text_header.addWidget(QLabel("Reviewed text (Markdown)"))
        text_header.addStretch()
        self.edit_page_button = QPushButton("Edit page")
        self.undo_page_edit_button = QPushButton("Undo page edit")
        self.save_page_button = QPushButton("Save")
        self.cancel_page_button = QPushButton("Cancel")
        for button in (self.edit_page_button, self.undo_page_edit_button, self.save_page_button,
                       self.cancel_page_button):
            text_header.addWidget(button)
        workspace_layout.addWidget(self.text_header)
        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setAcceptRichText(False)
        workspace_layout.addWidget(self.text, 2)
        self.tabs = QTabWidget()
        self.next_issue_button = QPushButton("Next issue")
        self.tabs.setCornerWidget(self.next_issue_button, Qt.Corner.TopRightCorner)
        workspace_layout.addWidget(self.tabs, 1)

        review = QWidget()
        review_layout = QVBoxLayout(review)
        boundary_row = QHBoxLayout()
        self.previous_boundary_label = QLabel("Previous page:")
        self.previous_boundary = QComboBox()
        self.next_boundary_label = QLabel("Next page:")
        self.next_boundary = QComboBox()
        for label, combo in ((self.previous_boundary_label, self.previous_boundary),
                             (self.next_boundary_label, self.next_boundary)):
            label.setBuddy(combo)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
            combo.addItem("Automatic", "auto")
            combo.addItem("Continue paragraph", "continue")
            combo.addItem("Start new paragraph", "separate")
            boundary_row.addWidget(label)
            boundary_row.addWidget(combo)
        review_layout.addLayout(boundary_row)
        self.boundary_status = QLabel()
        self.boundary_status.setWordWrap(True)
        review_layout.addWidget(self.boundary_status)
        self.suggestions = QListWidget()
        self.suggestions.setItemDelegate(ReviewItemDelegate(self.suggestions))
        review_layout.addWidget(self.suggestions)
        review_help = QLabel("With the list focused: A accept, R reject, Space next pending.")
        review_help.setWordWrap(True)
        review_layout.addWidget(review_help)
        decisions = QHBoxLayout()
        self.accept_button = QPushButton("Accept")
        self.correct_button = QPushButton("Enter correction...")
        self.correct_word_button = QPushButton("Mark word correct")
        self.reject_button = QPushButton("Reject")
        self.reset_button = QPushButton("Undo decision")
        for button in (self.accept_button, self.correct_button, self.correct_word_button,
                       self.reject_button, self.reset_button):
            decisions.addWidget(button)
        review_layout.addLayout(decisions)
        self.tabs.addTab(review, "Review text (0)")

        chapter_panel = QWidget()
        chapter_layout = QVBoxLayout(chapter_panel)
        self.chapters = QListWidget()
        self.chapters.setItemDelegate(ReviewItemDelegate(self.chapters))
        chapter_layout.addWidget(self.chapters)
        chapter_help = QLabel("Select a chapter to navigate; click text to place a break. "
                              "With the list focused: A accept, R reject, Space next pending.")
        chapter_help.setWordWrap(True)
        chapter_layout.addWidget(chapter_help)
        chapter_decisions = QHBoxLayout()
        self.accept_chapter_button = QPushButton("Accept")
        self.reject_chapter_button = QPushButton("Reject")
        self.add_chapter_button = QPushButton("Add at cursor")
        chapter_more = QPushButton("More")
        chapter_menu = QMenu(chapter_more)
        self.rename_chapter_action = chapter_menu.addAction("Rename...")
        self.place_chapter_action = chapter_menu.addAction("Place selected at cursor")
        self.remove_chapter_action = chapter_menu.addAction("Remove")
        chapter_more.setMenu(chapter_menu)
        for button in (self.accept_chapter_button, self.reject_chapter_button, self.add_chapter_button, chapter_more):
            chapter_decisions.addWidget(button)
        chapter_layout.addLayout(chapter_decisions)
        self.tabs.addTab(chapter_panel, "Chapters (0)")

        book_preview = QWidget()
        preview_layout = QVBoxLayout(book_preview)
        self.preview_message = QLabel()
        self.preview_message.setWordWrap(True)
        self.preview_message.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_message.hide()
        preview_layout.addWidget(self.preview_message)
        self.preview_warnings = QTextEdit()
        self.preview_warnings.setReadOnly(True)
        self.preview_warnings.setMaximumHeight(120)
        self.preview_warnings.hide()
        preview_layout.addWidget(self.preview_warnings)
        self.preview_text = QTextEdit()
        self.preview_text.setReadOnly(True)
        preview_layout.addWidget(self.preview_text, 1)
        self.tabs.addTab(book_preview, "Book preview")
        splitter.addWidget(workspace)
        splitter.setSizes([210, 520, 670])

        self.import_file_action.triggered.connect(self.import_file)
        self.import_folder_action.triggered.connect(self.import_folder)
        self.open_button.clicked.connect(self.open_project)
        self.process_button.clicked.connect(self.start_processing)
        self.recheck_button.clicked.connect(self.recheck_spelling)
        self.dictionary_button.clicked.connect(self.edit_dictionary)
        self.pages.currentItemChanged.connect(self.show_page)
        self.accept_button.clicked.connect(lambda: self.decide("accepted"))
        self.correct_button.clicked.connect(self.correct_suggestion)
        self.correct_word_button.clicked.connect(self.mark_word_correct)
        self.reject_button.clicked.connect(lambda: self.decide("rejected"))
        self.reset_button.clicked.connect(lambda: self.decide("pending"))
        self.previous_boundary.activated.connect(lambda _: self.change_paragraph_boundary(-1))
        self.next_boundary.activated.connect(lambda _: self.change_paragraph_boundary(0))
        self.edit_page_button.clicked.connect(self.begin_page_edit)
        self.save_page_button.clicked.connect(self.save_page_changes)
        self.cancel_page_button.clicked.connect(self.cancel_page_edit)
        self.undo_page_edit_button.clicked.connect(self.undo_page_changes)
        self.tabs.currentChanged.connect(self.workspace_changed)
        self.next_issue_button.clicked.connect(self.next_issue)
        self.chapters.currentItemChanged.connect(self.go_to_chapter)
        self.add_chapter_button.clicked.connect(lambda: self.save_chapter(False))
        self.place_chapter_action.triggered.connect(lambda: self.save_chapter(True))
        self.rename_chapter_action.triggered.connect(self.rename_selected_chapter)
        self.accept_chapter_button.clicked.connect(lambda: self.decide_chapter("accepted"))
        self.reject_chapter_button.clicked.connect(lambda: self.decide_chapter("rejected"))
        self.remove_chapter_action.triggered.connect(self.delete_chapter)
        self.review_shortcuts: list[QShortcut] = []
        for listing, decide in ((self.suggestions, self.decide), (self.chapters, self.decide_chapter)):
            listing.itemSelectionChanged.connect(lambda listing=listing: self.update_review_item_colors(listing))
            for key, action in (
                ("A", lambda decide=decide: decide("accepted")),
                ("R", lambda decide=decide: decide("rejected")),
                ("Space", lambda: self.next_issue(pending_only=True)),
            ):
                shortcut = QShortcut(QKeySequence(key), listing)
                shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
                shortcut.activated.connect(action)
                self.review_shortcuts.append(shortcut)
        self.update_issue_tabs()
        self.update_buttons()

    def add_review_item(self, listing: QListWidget, item: QListWidgetItem,
                        decide: Callable[[str], None]) -> None:
        listing.addItem(item)
        row = QWidget()
        row.setToolTip(item.text())
        layout = QHBoxLayout(row)
        layout.setContentsMargins(4, 2, 4, 2)
        text = QLabel(item.text())
        text.setObjectName("reviewItemText")
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setToolTip(item.text())
        text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(text, 1)
        for label, status in (("Accept", "accepted"), ("Reject", "rejected")):
            button = QPushButton(label)
            button.setObjectName(f"inline{label}")
            button.setAccessibleName(f"{label}: {item.text()}")
            button.setToolTip(f"{label} (or press {label[0]} when the list is focused)")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setEnabled(bool(item.flags() & Qt.ItemFlag.ItemIsEnabled))
            if status == "accepted" and item.data(Qt.ItemDataRole.UserRole + 6):
                button.setEnabled(False)
            button.clicked.connect(
                lambda checked=False, status=status: self.decide_inline(listing, item, decide, status)
            )
            layout.addWidget(button)
        item.setSizeHint(row.sizeHint())
        listing.setItemWidget(item, row)

    def update_review_item_colors(self, listing: QListWidget) -> None:
        for index in range(listing.count()):
            item = listing.item(index)
            row = listing.itemWidget(item)
            if row is None:
                continue
            text = row.findChild(QLabel, "reviewItemText")
            if text is None:
                continue
            if item.isSelected():
                color = listing.palette().color(QPalette.ColorRole.HighlightedText)
            elif item.foreground().style() != Qt.BrushStyle.NoBrush:
                color = item.foreground().color()
            else:
                color = listing.palette().color(QPalette.ColorRole.Text)
            palette = text.palette()
            palette.setColor(QPalette.ColorRole.WindowText, color)
            text.setPalette(palette)

    def decide_inline(self, listing: QListWidget, item: QListWidgetItem,
                      decide: Callable[[str], None], status: str) -> None:
        listing.setCurrentItem(item)
        listing.setFocus()
        decide(status)

    def error(self, title: str, exc: object) -> None:
        QMessageBox.critical(self, title, str(exc))

    def update_buttons(self) -> None:
        busy = self.worker is not None
        editing = self.editing_page is not None
        self.new_button.setEnabled(not busy and not editing)
        self.open_button.setEnabled(not busy and not editing)
        self.process_button.setEnabled(self.project is not None and not busy and not editing)
        self.recheck_button.setEnabled(self.project is not None and not busy and not editing)
        self.dictionary_button.setEnabled(self.project is not None and not busy and not editing)
        self.export_button.setEnabled(self.project is not None and self.book_complete and not busy and not editing)
        self.pages.setEnabled(not editing)
        self.tabs.setEnabled(not editing)
        self.tabs.setTabEnabled(2, self.project is not None and not busy)
        self.edit_page_button.setVisible(not editing)
        self.edit_page_button.setEnabled(self.page_complete and not editing)
        self.undo_page_edit_button.setVisible(not editing and self.page_has_edit)
        self.save_page_button.setVisible(editing)
        self.cancel_page_button.setVisible(editing)
        self.previous_boundary.setEnabled(not busy and not editing and bool(self.previous_boundary.property("available")))
        self.next_boundary.setEnabled(not busy and not editing and bool(self.next_boundary.property("available")))

    def refresh_paragraph_controls(self, db: sqlite3.Connection, number: int) -> None:
        messages = []
        for offset, label, combo in ((-1, self.previous_boundary_label, self.previous_boundary),
                                     (0, self.next_boundary_label, self.next_boundary)):
            left = number + offset
            label.setText(f"Pages {left}-{left + 1}:")
            available = page_text(db, left) is not None and page_text(db, left + 1) is not None
            combo.setProperty("available", available)
            row = db.execute("SELECT * FROM paragraph_boundaries WHERE left_page = ?", (left,)).fetchone()
            combo.blockSignals(True)
            if available:
                outcome, warnings = automatic_paragraph_boundary(db, left)
                right_text = page_text(db, left + 1)
                if right_text is not None and detected_first_line_indent(db, left + 1, right_text):
                    messages.append(f"Pages {left}-{left + 1}: possible paragraph indent at the top "
                                    f"of page {left + 1}.")
                descriptions = {"continue": "continue paragraph", "separate": "start new paragraph",
                                "word": "join word"}
                combo.setItemText(0, f"Automatic: {descriptions[outcome]}")
                combo.setToolTip("If Automatic is selected:\n" + "\n".join(warnings) if warnings else "")
            else:
                combo.setItemText(0, "Automatic")
                combo.setToolTip("Both adjacent pages must be processed.")
            combo.setCurrentIndex(combo.findData(row["decision"] if row is not None else "auto"))
            combo.blockSignals(False)
            if row is not None and not paragraph_boundary_current(db, row):
                messages.append(f"Pages {left}-{left + 1}: boundary changed; choose again.")
            elif row is not None and row["decision"] == "continue":
                problem = paragraph_continue_problem(db, left)
                if problem:
                    messages.append(f"Pages {left}-{left + 1}: {problem}")
            elif row is not None and row["decision"] == "separate":
                join = db.execute("SELECT status FROM page_joins WHERE left_page = ?", (left,)).fetchone()
                if join is not None and join["status"] == "accepted":
                    messages.append(f"Pages {left}-{left + 1}: the paragraph break overrides the accepted word join.")
        self.boundary_status.setText("\n".join(messages))
        self.boundary_status.setVisible(bool(messages))

    def change_paragraph_boundary(self, offset: int) -> None:
        if self.project is None or self.pages.currentItem() is None:
            return
        number = self.pages.currentItem().data(Qt.ItemDataRole.UserRole)
        combo = self.previous_boundary if offset == -1 else self.next_boundary
        try:
            set_paragraph_decision(self.project, number + offset, combo.currentData())
            self.refresh_pages(number)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not save paragraph boundary", exc)
            self.refresh_pages(number)

    def import_file(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "Select a book", str(ROOT),
            "Supported books (*.pdf *.cbz *.zip *.rar *.cbr);;PDF documents (*.pdf);;"
            "Image archives (*.cbz *.zip *.rar *.cbr)",
        )
        if filename:
            self.import_source(Path(filename))

    def import_folder(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "Select an image folder", str(ROOT))
        if directory:
            self.import_source(Path(directory))

    def import_source(self, source: Path) -> None:
        try:
            inventory = inspect_source(source)
            dialog = Preflight(inventory, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            default_name = source.name if source.is_dir() else source.stem
            name, ok = QInputDialog.getText(self, "Project name", "Project name:", text=default_name)
            if not ok:
                return
            first, last = dialog.first.value(), dialog.last.value()
            if source.suffix.casefold() in {".rar", ".cbr"} and source.is_file():
                project = FileTaskDialog(
                    lambda: create_project(source, inventory, first, last, name), self,
                    "Importing RAR / CBR", "Preparing RAR support and copying pages.\n"
                    "If 7-Zip is missing, a verified portable copy will be downloaded.",
                ).run_task()
            else:
                project = create_project(source, inventory, first, last, name)
            try:
                create_project_file(project, PROJECTS)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise ValueError(f"The workspace was created at {project}, "
                                 f"but its project file could not be saved: {exc}") from exc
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
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.error("Could not open project", exc)

    def load_project(self, project: Path) -> None:
        with connect(project) as db:
            require_legacy_editing(db)
            source = db.execute("SELECT value FROM metadata WHERE key = 'source_name'").fetchone()
            name = db.execute("SELECT value FROM metadata WHERE key = 'project_name'").fetchone()
            if source is None or name is None or not name["value"]:
                raise ValueError("The project database is incomplete.")
            project_source_path(project, db)
            ensure_join_table(db)
            ensure_chapter_tables(db)
            ensure_suggestion_originals(db)
            ensure_spelling_tables(db)
            ensure_page_edit_tables(db)
            db.execute("BEGIN IMMEDIATE")
            backfill_reviewable_boundaries(db)
        book_error: str | None = None
        try:
            save_book_markdown(project)
        except (OSError, ValueError, sqlite3.Error) as exc:
            book_error = str(exc)
        self.project = project
        self.setWindowTitle(f"ScanConverter - {name['value']}")
        self.refresh_pages()
        self.update_buttons()
        if book_error is not None:
            self.error("Book Markdown unavailable",
                       f"The project opened for review, but its Markdown could not be updated: {book_error}\n\n"
                       "Review and repair the chapter entries, or resolve the file error, then retry preview or export.")

    def refresh_pages(self, selected: int | None = None) -> None:
        if self.project is None or self.editing_page is not None:
            return
        current = self.pages.currentItem()
        if selected is None and current is not None:
            selected = current.data(Qt.ItemDataRole.UserRole)
        with connect(self.project) as db:
            pages = db.execute("SELECT number, entry, status, error FROM pages ORDER BY number").fetchall()
            self.review_issues = collect_review_issues(db)
            pending = len(self.review_issues)
        complete = sum(page["status"] == "complete" for page in pages)
        self.book_complete = bool(pages) and complete == len(pages)
        failed = sum(page["status"] == "failed" for page in pages)
        self.status.setText(f"{complete}/{len(pages)} pages processed; {failed} failed; {pending} suggestions awaiting review."
                            + (" Processing in background..." if self.worker else ""))
        self.pages.blockSignals(True)
        self.pages.clear()
        chosen = None
        for page in pages:
            item = QListWidgetItem(f"{page['number']}: {page['status']}\n{page['entry']}")
            item.setData(Qt.ItemDataRole.UserRole, page["number"])
            self.pages.addItem(item)
            if page["number"] == selected:
                chosen = item
        self.pages.blockSignals(False)
        self.pages.setCurrentItem(chosen or self.pages.item(0))
        self.show_page()
        self.refresh_chapters()
        if self.tabs.currentIndex() == 2:
            self.refresh_preview()
        self.update_buttons()

    def refresh_chapters(self, selected: int | None = None) -> None:
        if self.project is None:
            return
        current = self.chapters.currentItem()
        if selected is None and current is not None:
            selected = current.data(Qt.ItemDataRole.UserRole)
        with connect(self.project) as db:
            entries = db.execute(
                "SELECT * FROM chapters ORDER BY page_number, raw_offset IS NULL, raw_offset, id"
            ).fetchall()
            states = [(entry, chapter_position(db, entry)) for entry in entries]
            page = self.pages.currentItem()
            if page is not None:
                self.refresh_paragraph_controls(db, page.data(Qt.ItemDataRole.UserRole))
        self.chapter_issues = [
            (entry["page_number"], entry["id"]) for entry, position in states
            if entry["status"] == "pending" or (entry["status"] == "accepted" and position is None)
        ]
        self.pending_chapters = [(entry["page_number"], entry["id"]) for entry, _ in states
                                 if entry["status"] == "pending"]
        self.chapters.blockSignals(True)
        self.chapters.clear()
        chosen = None
        for entry, position in states:
            state = entry["status"] if position is not None else f"{entry['status']}, unplaced"
            origin = entry["origin"]
            if origin == "marker" and entry["default_status"] == "accepted":
                origin += "; automatic default"
            item = QListWidgetItem(f"Page {entry['page_number']} [{state}; {origin}]\n{entry['title']}")
            item.setData(Qt.ItemDataRole.UserRole, entry["id"])
            if entry["status"] == "accepted" and position is not None:
                item.setBackground(CHAPTER_BACKGROUND)
                item.setForeground(CHAPTER_FOREGROUND)
            self.add_review_item(self.chapters, item, self.decide_chapter)
            if entry["id"] == selected:
                chosen = item
        if chosen is not None:
            self.chapters.setCurrentItem(chosen)
        self.chapters.blockSignals(False)
        self.update_review_item_colors(self.chapters)
        self.highlight_chapters()
        self.update_issue_tabs()

    def update_issue_tabs(self, *_: object) -> None:
        self.tabs.setTabText(0, f"Review text ({len(self.review_issues)})")
        self.tabs.setTabText(1, f"Chapters ({len(self.chapter_issues)})")
        index = self.tabs.currentIndex()
        active = self.review_issues if index == 0 else self.chapter_issues if index == 1 else []
        self.next_issue_button.setEnabled(bool(active))

    def workspace_changed(self, index: int) -> None:
        reviewing = index != 2
        self.text_header.setVisible(reviewing)
        self.text.setVisible(reviewing)
        self.next_issue_button.setVisible(reviewing)
        self.update_issue_tabs()
        if not reviewing:
            self.refresh_preview()

    def next_issue(self, pending_only: bool = False) -> None:
        if self.project is None or self.tabs.currentIndex() == 2:
            return
        try:
            if self.tabs.currentIndex() == 1:
                chapter_issues = self.pending_chapters if pending_only else self.chapter_issues
                if not chapter_issues:
                    return
                current = self.chapters.currentItem()
                if current is not None:
                    issue_ids = {key for _, key in chapter_issues}
                    current_row = self.chapters.currentRow()
                    rows = list(range(current_row + 1, self.chapters.count())) + list(range(current_row + 1))
                    target_id = next((self.chapters.item(row).data(Qt.ItemDataRole.UserRole) for row in rows
                                      if self.chapters.item(row).data(Qt.ItemDataRole.UserRole) in issue_ids),
                                     None)
                    if target_id is None:
                        raise ValueError("The chapter issue is no longer available.")
                else:
                    page = self.pages.currentItem()
                    number = page.data(Qt.ItemDataRole.UserRole) if page is not None else 0
                    target_id = next((key for issue_page, key in chapter_issues if issue_page >= number),
                                     chapter_issues[0][1])
                for index in range(self.chapters.count()):
                    item = self.chapters.item(index)
                    if item.data(Qt.ItemDataRole.UserRole) == target_id:
                        if self.chapters.currentItem() == item:
                            self.go_to_chapter(item)
                        else:
                            self.chapters.setCurrentItem(item)
                        self.chapters.scrollToItem(item)
                        return
                raise ValueError("The chapter issue is no longer available.")
            review_issues = ([issue for issue in self.review_issues if issue.pending]
                             if pending_only else self.review_issues)
            if not review_issues:
                return
            current = self.suggestions.currentItem()
            if current is not None:
                kind = "join" if current.data(Qt.ItemDataRole.UserRole + 2) == "join" else "suggestion"
                selected = ReviewIssue(
                    current.data(Qt.ItemDataRole.UserRole + 5),
                    current.data(Qt.ItemDataRole.UserRole + 4), kind,
                    current.data(Qt.ItemDataRole.UserRole),
                )
                target = next((issue for issue in review_issues if issue > selected), review_issues[0])
            else:
                page = self.pages.currentItem()
                number = page.data(Qt.ItemDataRole.UserRole) if page is not None else 0
                target = next((issue for issue in review_issues if issue.page >= number),
                              review_issues[0])
            for index in range(self.pages.count()):
                item = self.pages.item(index)
                if item.data(Qt.ItemDataRole.UserRole) == target.page:
                    self.pages.setCurrentItem(item)
                    break
            for index in range(self.suggestions.count()):
                item = self.suggestions.item(index)
                kind = "join" if item.data(Qt.ItemDataRole.UserRole + 2) == "join" else "suggestion"
                if kind == target.kind and item.data(Qt.ItemDataRole.UserRole) == target.key:
                    self.suggestions.setCurrentItem(item)
                    self.suggestions.scrollToItem(item)
                    return
            raise ValueError("The review issue is no longer available.")
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not navigate to issue", exc)

    def highlight_chapters(self) -> None:
        item = self.pages.currentItem()
        if self.project is None or item is None:
            self.text.setExtraSelections([])
            return
        number = item.data(Qt.ItemDataRole.UserRole)
        with connect(self.project) as db:
            text = page_text(db, number)
            chapters = db.execute(
                "SELECT * FROM chapters WHERE page_number = ? AND status = 'accepted' ORDER BY raw_offset, id",
                (number,),
            ).fetchall()
            positions = [position for chapter in chapters
                         if (position := chapter_position(db, chapter)) is not None]
        if text is None or not positions:
            self.text.setExtraSelections([])
            return
        if text != self.text.toPlainText():
            self.text.setExtraSelections([])
            self.status.setText("Chapter highlighting unavailable: displayed text differs from the reviewed page.")
            return
        selections = []
        for position in positions:
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(self.text.document())
            selection.cursor.setPosition(len(text[:position].encode("utf-16-le")) // 2)
            selection.cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
            selection.format.setBackground(CHAPTER_BACKGROUND)
            selection.format.setForeground(CHAPTER_FOREGROUND)
            if not selection.cursor.hasSelection():
                selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            selections.append(selection)
        self.text.setExtraSelections(selections)

    def go_to_chapter(self, item: QListWidgetItem | None, *_: object) -> None:
        if self.project is None or item is None:
            return
        try:
            with connect(self.project) as db:
                chapter = db.execute("SELECT * FROM chapters WHERE id = ?",
                                     (item.data(Qt.ItemDataRole.UserRole),)).fetchone()
                if chapter is None:
                    raise ValueError("The chapter entry no longer exists.")
                position = chapter_position(db, chapter)
                expected = page_text(db, chapter["page_number"])
            for index in range(self.pages.count()):
                page_item = self.pages.item(index)
                if page_item.data(Qt.ItemDataRole.UserRole) == chapter["page_number"]:
                    self.pages.setCurrentItem(page_item)
                    break
            if position is not None and expected is not None and expected == self.text.toPlainText():
                cursor = self.text.textCursor()
                cursor.setPosition(len(expected[:position].encode("utf-16-le")) // 2)
                self.text.setTextCursor(cursor)
                self.text.ensureCursorVisible()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not navigate to chapter", exc)

    def save_chapter(self, place_selected: bool) -> None:
        if self.project is None or self.pages.currentItem() is None:
            return
        item = self.chapters.currentItem() if place_selected else None
        if place_selected and item is None:
            self.error("Cannot place chapter", "Select a chapter candidate first.")
            return
        try:
            number = self.pages.currentItem().data(Qt.ItemDataRole.UserRole)
            with connect(self.project) as db:
                text = page_text(db, number)
                chapter = (db.execute("SELECT * FROM chapters WHERE id = ?",
                                      (item.data(Qt.ItemDataRole.UserRole),)).fetchone()
                           if item is not None else None)
            if text is None:
                raise ValueError("Select a processed page.")
            if text != self.text.toPlainText():
                raise ValueError("The displayed text does not match the reviewed page; select the page again.")
            if place_selected and (chapter is None or chapter["page_number"] != number):
                raise ValueError("Select the candidate's source page before placing it.")
            qt_position = self.text.textCursor().position()
            position = len(text.encode("utf-16-le")[:qt_position * 2].decode("utf-16-le"))
            line = text[position:].split("\n", 1)[0].strip().lstrip("#").strip()
            default = chapter["title"] if chapter is not None else (line[:100] or "Untitled chapter")
            title, ok = QInputDialog.getText(self, "Chapter title", "Heading in assembled book:", text=default)
            if not ok:
                return
            chapter_id = add_chapter(self.project, number, position, title,
                                     chapter["id"] if chapter is not None else None)
            self.refresh_chapters(chapter_id)
        except (OSError, ValueError, UnicodeError, sqlite3.Error) as exc:
            self.error("Could not save chapter", exc)

    def decide_chapter(self, status: str) -> None:
        item = self.chapters.currentItem()
        if item is None or self.project is None:
            return
        try:
            chapter_id = item.data(Qt.ItemDataRole.UserRole)
            set_chapter_decision(self.project, chapter_id, status)
            self.refresh_chapters(chapter_id)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not save chapter decision", exc)

    def rename_selected_chapter(self) -> None:
        item = self.chapters.currentItem()
        if item is None or self.project is None:
            return
        try:
            chapter_id = item.data(Qt.ItemDataRole.UserRole)
            with connect(self.project) as db:
                chapter = db.execute("SELECT title FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
            if chapter is None:
                raise ValueError("The chapter entry no longer exists.")
            title, ok = QInputDialog.getText(
                self, "Rename chapter", "Heading in assembled book:", text=chapter["title"]
            )
            if ok:
                rename_chapter(self.project, chapter_id, title)
                self.refresh_chapters(chapter_id)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not rename chapter", exc)

    def delete_chapter(self) -> None:
        item = self.chapters.currentItem()
        if item is None or self.project is None:
            return
        try:
            remove_chapter(self.project, item.data(Qt.ItemDataRole.UserRole))
            self.refresh_chapters()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not remove chapter", exc)

    def show_page(self, *_: object) -> None:
        item = self.pages.currentItem()
        if item is None or self.project is None or self.editing_page is not None:
            return
        number = item.data(Qt.ItemDataRole.UserRole)
        try:
            with connect(self.project) as db:
                page = db.execute("SELECT * FROM pages WHERE number = ?", (number,)).fetchone()
                suggestions = db.execute(
                    "SELECT s.*, o.replacement AS suggested_replacement, "
                    "EXISTS(SELECT 1 FROM page_edit_changes e WHERE e.suggestion_id = s.id) AS manual_edit "
                    "FROM suggestions s "
                    "LEFT JOIN suggestion_originals o ON o.suggestion_id = s.id "
                    "WHERE s.page_number = ? ORDER BY s.start, s.end, s.id", (number,)
                ).fetchall()
                approved_words = dictionary_words(db)
                has_edit = db.execute("SELECT 1 FROM page_edits WHERE page_number = ? LIMIT 1", (number,)).fetchone()
                joins = db.execute(
                    "SELECT * FROM page_joins WHERE left_page = ? OR right_page = ? ORDER BY left_page",
                    (number, number),
                ).fetchall()
                join_states = [(join, join_is_current(db, join)) for join in joins]
                self.refresh_paragraph_controls(db, number)
            self.suggestions.clear()
            self.page_complete = page["status"] == "complete"
            self.page_has_edit = has_edit is not None
            self.update_buttons()
            if page["status"] == "complete":
                raw = page["raw_text"]
                self.text.setPlainText(reviewed_text(raw, suggestions))
                for suggestion in suggestions:
                    if suggestion["manual_edit"]:
                        continue
                    if (suggestion["status"] == "pending" and suggestion["replacement"]
                            and dictionary_key(suggestion["original"]) in approved_words):
                        continue
                    start, end = suggestion["start"], suggestion["end"]
                    context = raw[max(0, start - 35):min(len(raw), end + 35)].replace("\n", " ")
                    if suggestion["replacement"] == "":
                        description = f"Auto-removed header/footer: {suggestion['original'].strip()}"
                    elif suggestion["no_replacement"] and suggestion["replacement"] == suggestion["original"]:
                        description = f"{suggestion['original']} (no replacement suggested)"
                    else:
                        description = f"{suggestion['original']} -> {suggestion['replacement']}"
                        if suggestion["suggested_replacement"] is not None:
                            if suggestion["no_replacement"]:
                                description += " (manual; no replacement was suggested)"
                            else:
                                description += f" (manual; suggested: {suggestion['suggested_replacement']})"
                    state = suggestion["status"]
                    if state == "superseded":
                        state = "superseded by page edit"
                    stale = bool(suggestion["replacement"] and splits_apostrophe_word(raw, start, end))
                    if stale:
                        state += "; stale: partial apostrophe word"
                    entry = QListWidgetItem(f"[{state}] {description}\n...{context}...")
                    entry.setData(Qt.ItemDataRole.UserRole, suggestion["id"])
                    entry.setData(Qt.ItemDataRole.UserRole + 1, suggestion["replacement"] == "")
                    entry.setData(Qt.ItemDataRole.UserRole + 3, stale)
                    entry.setData(Qt.ItemDataRole.UserRole + 4, start)
                    entry.setData(Qt.ItemDataRole.UserRole + 5, number)
                    entry.setData(Qt.ItemDataRole.UserRole + 6, bool(
                        suggestion["no_replacement"] and suggestion["replacement"] == suggestion["original"]
                    ))
                    if suggestion["status"] == "superseded":
                        entry.setFlags(entry.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                    self.add_review_item(self.suggestions, entry, self.decide)
                for join, current in join_states:
                    state = join["status"] if current or join["status"] == "rejected" else "stale"
                    entry = QListWidgetItem(
                        f"[{state}] Page {join['left_page']}-{join['right_page']} word join: "
                        f"{join['left_fragment']}- / {join['right_fragment']} -> "
                        f"{join['left_fragment']}{join['right_fragment']}"
                    )
                    entry.setData(Qt.ItemDataRole.UserRole, join["left_page"])
                    entry.setData(Qt.ItemDataRole.UserRole + 2, "join")
                    entry.setData(Qt.ItemDataRole.UserRole + 4, sys.maxsize)
                    entry.setData(Qt.ItemDataRole.UserRole + 5, join["left_page"])
                    self.add_review_item(self.suggestions, entry, self.decide)
            else:
                self.text.setPlainText(page["error"] or f"Page {page['status']}; not yet processed.")
            image = page_image(self.project, page["entry"])
            output = io.BytesIO()
            image.thumbnail((1000, 1600))
            image.save(output, format="PNG")
            pixmap = QPixmap()
            if not pixmap.loadFromData(output.getvalue()):
                raise ValueError("Could not display page image.")
            self.image.setPixmap(pixmap)
            self.highlight_chapters()
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
            self.page_complete = False
            self.page_has_edit = False
            self.update_buttons()
            self.image.clear()
            self.image.setText(f"Could not display page: {exc}")

    def begin_page_edit(self) -> None:
        if self.project is None or self.pages.currentItem() is None or not self.page_complete:
            return
        try:
            number = self.pages.currentItem().data(Qt.ItemDataRole.UserRole)
            with connect(self.project) as db:
                current = page_text(db, number)
            if current is None or current != self.text.toPlainText():
                raise ValueError("The displayed text does not match the saved page; select the page again.")
            self.editing_page = number
            self.edit_original = current
            self.text.setExtraSelections([])
            self.text.setReadOnly(False)
            self.text.setFocus()
            self.update_buttons()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not edit page", exc)

    def finish_page_edit(self) -> None:
        number = self.editing_page
        self.editing_page = None
        self.edit_original = ""
        self.text.setReadOnly(True)
        self.update_buttons()
        self.refresh_pages(number)

    def save_page_changes(self) -> None:
        if self.project is None or self.editing_page is None:
            return
        try:
            save_page_edit(self.project, self.editing_page, self.edit_original, self.text.toPlainText())
            self.finish_page_edit()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not save page edit", exc)

    def cancel_page_edit(self) -> None:
        if self.editing_page is not None:
            self.finish_page_edit()

    def undo_page_changes(self) -> None:
        if self.project is None or self.pages.currentItem() is None or self.editing_page is not None:
            return
        number = self.pages.currentItem().data(Qt.ItemDataRole.UserRole)
        try:
            undo_page_edit(self.project, number)
            self.refresh_pages(number)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not undo page edit", exc)

    def decide(self, status: str) -> None:
        item = self.suggestions.currentItem()
        if item is None or self.project is None:
            return
        row = self.suggestions.currentRow()
        try:
            if item.data(Qt.ItemDataRole.UserRole + 2) == "join":
                set_join_decision(self.project, item.data(Qt.ItemDataRole.UserRole), status)
            else:
                if status == "pending" and item.data(Qt.ItemDataRole.UserRole + 1):
                    status = "accepted"
                set_decision(self.project, item.data(Qt.ItemDataRole.UserRole), status)
            self.refresh_pages()
            self.suggestions.setCurrentRow(row)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not save decision", exc)

    def correct_suggestion(self) -> None:
        item = self.suggestions.currentItem()
        if item is None or self.project is None:
            return
        if (item.data(Qt.ItemDataRole.UserRole + 1)
                or item.data(Qt.ItemDataRole.UserRole + 2) == "join"):
            self.error("Cannot enter correction", "Select a spelling suggestion.")
            return
        if item.data(Qt.ItemDataRole.UserRole + 3):
            self.error("Cannot enter correction", "This outdated suggestion splits a word; reject or undo it.")
            return
        row = self.suggestions.currentRow()
        try:
            suggestion_id = item.data(Qt.ItemDataRole.UserRole)
            with connect(self.project) as db:
                suggestion = db.execute("SELECT original, replacement FROM suggestions WHERE id = ?",
                                        (suggestion_id,)).fetchone()
            if suggestion is None:
                raise ValueError("The suggestion no longer exists.")
            replacement, ok = QInputDialog.getText(
                self, "Enter correction", f"Replace '{suggestion['original']}' with:",
                text="" if item.data(Qt.ItemDataRole.UserRole + 6) else suggestion["replacement"],
            )
            if not ok:
                return
            set_custom_correction(self.project, suggestion_id, replacement)
            self.refresh_pages()
            self.suggestions.setCurrentRow(row)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not save correction", exc)

    def mark_word_correct(self) -> None:
        item = self.suggestions.currentItem()
        if item is None or self.project is None:
            return
        if item.data(Qt.ItemDataRole.UserRole + 1) or item.data(Qt.ItemDataRole.UserRole + 2) == "join":
            self.error("Cannot add word", "Select a pending spelling suggestion.")
            return
        try:
            with connect(self.project) as db:
                suggestion = db.execute("SELECT original, status FROM suggestions WHERE id = ?",
                                        (item.data(Qt.ItemDataRole.UserRole),)).fetchone()
                words = list(dictionary_words(db).values())
            if suggestion is None or suggestion["status"] != "pending":
                raise ValueError("Select a pending spelling suggestion.")
            save_dictionary(self.project, words + [suggestion["original"]], expected=words)
            self.refresh_pages()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not add word to dictionary", exc)

    def edit_dictionary(self) -> None:
        if self.project is None:
            return
        try:
            with connect(self.project) as db:
                words = list(dictionary_words(db).values())
            text, ok = QInputDialog.getMultiLineText(
                self, "Project dictionary",
                "Enter one correct word or name per line. Matching is case-insensitive.",
                "\n".join(words),
            )
            if ok:
                save_dictionary(self.project, text.splitlines(), expected=words)
                self.refresh_pages()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Could not save dictionary", exc)

    def refresh_preview(self) -> None:
        if self.project is None:
            return
        try:
            text, warnings = preview_book(self.project)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.preview_text.clear()
            self.preview_warnings.clear()
            self.preview_warnings.hide()
            self.preview_message.setText(f"Cannot preview book: {exc}")
            self.preview_message.show()
            return
        self.preview_message.hide()
        self.preview_warnings.setPlainText("Warnings:\n" + "\n".join(warnings) if warnings else "")
        self.preview_warnings.setVisible(bool(warnings))
        if self.preview_text.toPlainText() != text:
            self.preview_text.setPlainText(text)

    def export_document(self, format: str) -> None:
        if self.project is None or self.worker is not None or self.editing_page is not None:
            return
        try:
            snapshot = save_book_markdown(self.project)
            if snapshot is None:
                raise ValueError("Complete all selected pages before exporting the book.")
            _, warnings = snapshot
            with connect(self.project) as db:
                name = db.execute("SELECT value FROM metadata WHERE key = 'project_name'").fetchone()
                if name is None or not name["value"]:
                    raise ValueError("The project database is missing its project name.")
                basename = safe_project_filename(name["value"])
                text_issues = len(collect_review_issues(db))
                chapters = db.execute("SELECT * FROM chapters WHERE status != 'rejected'").fetchall()
                chapter_issues = sum(
                    chapter["status"] == "pending" or chapter_position(db, chapter) is None for chapter in chapters
                )
            if text_issues or chapter_issues or warnings:
                confirmation = QMessageBox(self)
                confirmation.setWindowTitle("Export with unresolved items?")
                confirmation.setIcon(QMessageBox.Icon.Warning)
                confirmation.setText(
                    f"{text_issues} text review items; {chapter_issues} chapter items; "
                    f"{len(warnings)} book warnings remain."
                )
                confirmation.setInformativeText("Export the current reviewed text anyway?")
                if warnings:
                    confirmation.setDetailedText("\n".join(warnings))
                confirmation.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                confirmation.setDefaultButton(QMessageBox.StandardButton.No)
                if confirmation.exec() != QMessageBox.StandardButton.Yes:
                    return
            labels = {"md": "Markdown", "docx": "Word document", "odt": "OpenDocument"}
            directory = self.project / "exports"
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
            project = self.project
            FileTaskDialog(
                lambda: export_book(project, destination, format), self,
                "Exporting book", f"Saving the reviewed book as {format.upper()}...",
            ).run_task()
            self.status.setText(f"Exported {format.upper()}: {destination}")
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.error("Export failed", exc)

    def start_processing(self) -> None:
        self.start_worker(False)

    def recheck_spelling(self) -> None:
        self.start_worker(True)

    def start_worker(self, recheck: bool) -> None:
        if self.project is None or self.worker is not None:
            return
        with connect(self.project) as db:
            count = db.execute("SELECT count(*) FROM pages WHERE status " +
                               ("= 'complete'" if recheck else "!= 'complete'")).fetchone()[0]
        if not count:
            QMessageBox.information(self, "Processing", "No completed pages to recheck." if recheck
                                    else "All selected pages have already been processed.")
            return
        if recheck and QMessageBox.question(
            self, "Recheck spelling",
            "Recheck saved OCR with local LanguageTool? Pending spelling suggestions will be replaced; "
            "accepted and rejected decisions and page edits will be preserved. OCR will not be rerun.",
        ) != QMessageBox.StandardButton.Yes:
            return
        self.worker_error = ""
        self.stderr = ""
        self.rechecking = recheck
        self.worker = QProcess(self)
        self.worker.setProgram(sys.executable)
        self.worker.setArguments([str(ROOT / "worker.py"), str(self.project)]
                                 + (["--recheck-spelling"] if recheck else []))
        self.worker.setWorkingDirectory(str(ROOT))
        self.worker.readyReadStandardOutput.connect(self.worker_output)
        self.worker.readyReadStandardError.connect(self.worker_stderr)
        self.worker.errorOccurred.connect(self.worker_process_error)
        self.worker.finished.connect(self.worker_finished)
        self.worker.start()
        self.update_buttons()
        self.status.setText("Starting local LanguageTool..." if recheck
                            else "Starting Marker and local LanguageTool...")

    def worker_output(self) -> None:
        if self.worker is None:
            return
        while self.worker.canReadLine():
            line = bytes(self.worker.readLine()).decode("utf-8", errors="replace").strip()
            if not line.startswith("SC_EVENT "):
                continue
            event = json.loads(line[len("SC_EVENT "):])
            if event["event"] == "error":
                self.worker_error = event["message"]
            elif event["event"] == "page":
                self.refresh_pages()
            elif event["event"] == "processing":
                self.status.setText(f"Rechecking spelling on page {event['number']}..." if self.rechecking
                                    else f"Processing page {event['number']} with Marker...")
            elif event["event"] == "loading":
                self.status.setText("Loading local LanguageTool..." if self.rechecking
                                    else "Loading Marker and LanguageTool locally...")

    def worker_stderr(self) -> None:
        if self.worker is not None:
            self.stderr = (self.stderr + bytes(self.worker.readAllStandardError()).decode("utf-8", errors="replace"))[-12000:]

    def worker_process_error(self, error: QProcess.ProcessError) -> None:
        if self.worker is not None:
            self.worker_error = self.worker.errorString()
            if error == QProcess.ProcessError.FailedToStart:
                self.worker = None
                self.update_buttons()
                self.refresh_pages()
                self.error("Processing stopped", self.worker_error)

    def worker_finished(self, exit_code: int, _: QProcess.ExitStatus) -> None:
        self.worker_output()
        self.worker_stderr()
        self.worker = None
        self.update_buttons()
        self.refresh_pages()
        if exit_code != 0 and not self.closing:
            self.error("Processing stopped", self.worker_error or self.stderr or f"Worker exited with code {exit_code}.")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.editing_page is not None and self.text.toPlainText() != self.edit_original:
            answer = QMessageBox.question(self, "Discard page edits?", "Discard unsaved page edits and close?")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        if self.worker is not None:
            answer = QMessageBox.question(self, "Stop processing?",
                                          "Stop the current run? Completed pages are saved.")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.closing = True
            worker = self.worker
            worker.kill()
            worker.waitForFinished(5000)
        event.accept()


if __name__ == "__main__":
    from whole_book_ui import WholeBookWindow

    app = QApplication(sys.argv)
    window = WholeBookWindow(Preflight, FileTaskDialog)
    window.show()
    sys.exit(app.exec())
