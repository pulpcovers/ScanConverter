import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QThread, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFormLayout, QLabel, QProgressBar,
    QSpinBox, QTextEdit, QVBoxLayout, QWidget,
)

from core import Inventory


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
        self.task: Callable[[], Path] | None = task
        self.result: Path | None = None
        self.error = ""

    def run(self) -> None:
        try:
            if self.task is None:
                raise ValueError("The file operation was already run.")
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
        """Run the task once, then release the thread, its captured data and this dialog."""
        try:
            self.task.start()
            self.exec()
        finally:
            self.task.wait()
            result, error = self.task.result, self.task.error
            self.task.task = None
            self.task.result = None
            self.deleteLater()
        if result is None:
            raise ValueError(error or "The file operation did not produce a result.")
        return result


if __name__ == "__main__":
    from whole_book_ui import WholeBookWindow

    app = QApplication(sys.argv)
    window = WholeBookWindow(Preflight, FileTaskDialog)
    window.show()
    sys.exit(app.exec())
