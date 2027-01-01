"""Benchmark the whole-book editor on an isolated copy of Delilah."""

import json
import os
import platform
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import psutil
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import core
from book_import import initialize_project
from whole_book_ui import WholeBookWindow


WORKSPACE = ROOT / "workspaces" / "Delilah-191113793c444df09235518408bec15f"
BASELINE = WORKSPACE / "project.pre-whole-book-reset.sqlite3"
REPORT = ROOT / "benchmarks" / "delilah-editor-results.json"


def reset_review(db, *, commit=True):
    """Reset this workspace's legacy review state, retaining OCR and dictionary."""
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='book_document'").fetchone():
        raise ValueError("This workspace already has a whole-book document.")
    db.execute("UPDATE suggestions SET replacement=(SELECT replacement FROM suggestion_originals "
               "WHERE suggestion_id=suggestions.id) WHERE id IN "
               "(SELECT suggestion_id FROM suggestion_originals)")
    db.execute("DELETE FROM suggestion_originals")
    db.execute("DELETE FROM suggestions WHERE id IN (SELECT suggestion_id FROM page_edit_changes)")
    db.execute("DELETE FROM page_edits")
    db.execute("UPDATE suggestions SET status=CASE WHEN replacement='' AND no_replacement=0 "
               "THEN 'accepted' ELSE 'pending' END")
    db.execute("UPDATE page_joins SET status=default_status")
    db.execute("DELETE FROM paragraph_boundaries")
    db.execute("DELETE FROM chapters WHERE origin='manual'")
    db.execute("UPDATE chapters SET status=default_status")
    numbers = [row[0] for row in db.execute("SELECT number FROM pages ORDER BY number")]
    if not numbers or numbers != list(range(numbers[0], numbers[-1] + 1)):
        raise ValueError("The page range is incomplete.")
    for key, value in (("book_document_model", "1"), ("book_document_first_page", str(numbers[0])),
                       ("book_document_last_page", str(numbers[-1]))):
        db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, value))
    if db.execute("PRAGMA foreign_key_check").fetchall():
        raise ValueError("Foreign key integrity check failed.")
    if commit:
        db.commit()


def timed(operation):
    start = time.perf_counter()
    value = operation()
    return value, time.perf_counter() - start


def main():
    process = psutil.Process()
    report = {
        "python": sys.version.split()[0], "platform": platform.platform(),
        "processor": platform.processor(), "logical_cpus": psutil.cpu_count(),
        "system_memory_gib": round(psutil.virtual_memory().total / 1024**3, 2),
        "display": "Qt offscreen", "scan_follow_note": "Same-page cached follow; not an image-load benchmark.",
    }
    with tempfile.TemporaryDirectory(prefix="delilah-editor-", dir=ROOT / "benchmarks") as directory:
        project = Path(directory)
        source_database = BASELINE if BASELINE.is_file() else WORKSPACE / "project.sqlite3"
        with closing(sqlite3.connect(source_database.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(project / "project.sqlite3")) as copy:
                source.backup(copy)
        shutil.copyfile(WORKSPACE / "source.cbz", project / "source.cbz")
        with closing(sqlite3.connect(project / "project.sqlite3")) as db:
            reset_review(db)
        print("Reset isolated copy; initializing document...", flush=True)
        (book, _), elapsed = timed(lambda: initialize_project(project))
        report["initialization_seconds"] = elapsed
        report["book"] = {"characters": len(book.text), "pages": len(book.markers),
                          "runs": len(book.runs), "blocks": len(book.blocks),
                          "issues": len(book.reviews),
                          "protected_blocks": sum(block.protected for block in book.blocks)}
        print(f"Initialized in {elapsed:.3f}s: {report['book']}", flush=True)

        application = QApplication.instance() or QApplication([])
        window = WholeBookWindow()
        def fail(title, message):
            raise RuntimeError(f"{title}: {message}")
        window.error = fail
        _, report["open_seconds"] = timed(lambda: window.load_project(project))
        window.show()
        application.processEvents()
        print(f"Opened in {report['open_seconds']:.3f}s; testing interaction...", flush=True)
        if window.book is None or window.projection is None or window.editor.isReadOnly():
            raise RuntimeError("The editor did not open an editable document.")

        eligible = [block for block in window.book.blocks
                    if not block.protected and block.kind == "paragraph" and block.end - block.start >= 10]
        if len(eligible) < 3:
            raise RuntimeError("Not enough editable paragraphs for the benchmark.")
        samples = []
        for label, block in (("start", eligible[0]), ("middle", eligible[len(eligible) // 2]),
                             ("end", eligible[-1])):
            position = block.start + 5
            cursor = window.editor.textCursor()
            cursor.setPosition(window.projection.qt[window.projection.display_position(position)])
            window.editor.setTextCursor(cursor)
            before = window.book.text
            _, elapsed = timed(lambda: QTest.keyClicks(window.editor, "x"))
            if window.unsaved or window.book.text != before[:position] + "x" + before[position:]:
                raise RuntimeError(f"The {label} edit was not saved correctly: {window.status.text()}")
            _, undo = timed(lambda: window.history(True))
            if window.book.text != before:
                raise RuntimeError(f"The {label} undo did not restore the book.")
            samples.append({"position": label, "typing_seconds": elapsed, "undo_seconds": undo})
            print(f"{label}: type {elapsed:.3f}s, undo {undo:.3f}s", flush=True)
        report["edits"] = samples
        report["typing_median_seconds"] = statistics.median(sample["typing_seconds"] for sample in samples)
        _, report["scan_follow_seconds"] = timed(window.follow_text)
        report["process_rss_mib"] = round(process.memory_info().rss / 1024**2, 1)
        report["process_peak_working_set_mib"] = round(process.memory_info().peak_wset / 1024**2, 1)
        report["database_mib_after_edits"] = round((project / "project.sqlite3").stat().st_size / 1024**2, 2)
        window.close()
        application.processEvents()
    REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
