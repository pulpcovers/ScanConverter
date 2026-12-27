# ScanConverter

ScanConverter is a local Windows desktop app for turning scanned books into
clean, reviewable text. It imports a PDF, CBZ/ZIP/RAR/CBR archive, or image
folder, runs OCR on each page entirely on your own machine, and opens the
result as a single whole-book document beside the original scans.

> **Status:** working prototype. Import, OCR, editing, and review work; the
> document-backed export (Markdown/DOCX/ODT, then EPUB) is still in progress.

## Features

- **Local OCR** with Marker VLM / Surya 2.5 through a project-owned llama.cpp
  server — no cloud services; pages and text stay on your computer.
- **Whole-book editor** (PySide6/Qt) with bold/italic, parts, chapters,
  sections, quotes, centering, and scene breaks.
- **Source-aware text:** every passage remembers which scanned page it came
  from, and the scan follows your cursor or issue selection.
- **Review queue in book order:** spelling suggestions (local LanguageTool),
  header/footer removals, cross-page word joins, paragraph continuations,
  chapter candidates, and protected OCR markup — accept, reject, or correct.
- **Persistent undo/redo** that survives closing and reopening a project.
  Original OCR output is never overwritten.

## Getting started

The app requires 64-bit Windows and Python 3.10+. Models, the llama.cpp
server, LanguageTool, and a Java runtime are **not included** in this
repository; download them separately as described in the
[user guide](USER_GUIDE.md#setup-windows).

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

## Documentation

- [USER_GUIDE.md](USER_GUIDE.md): setup, workflow, and tests
- [DEVELOPMENT.md](DEVELOPMENT.md): data model and persistence contracts
- [PROJECT_OUTLINE.md](PROJECT_OUTLINE.md): requirements, architecture, and roadmap

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The GUI and import tests expect a sample scan at
`test_inputs\galaxy-sample.cbz`. Sample books are not distributed with this
repository.
