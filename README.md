# ScanConverter

ScanConverter is a local Windows desktop app for turning scanned books into
clean, reviewable text. It imports a PDF, CBZ/ZIP/RAR/CBR archive, or image
folder, runs OCR on each page entirely on your own machine, and opens the
result as a single whole-book document beside the original scans.

> **Status:** working prototype. Import, OCR, editing, review, and whole-book
> Markdown/DOCX/ODT/EPUB export are available.

## Features

- **Local OCR** with Marker VLM / Surya 2.5 through a project-owned llama.cpp
  server — no cloud services; pages and text stay on your computer.
- **Whole-book editor** (PySide6/Qt) with bold/italic, parts, chapters,
  sections, quotes, centering, and scene breaks.
- **Source-aware text:** the scan follows your cursor or issue selection where
  source information is available; mappings can be approximate or missing.
- **Review queue in book order:** spelling suggestions (local LanguageTool),
  header/footer removals, cross-page word joins, paragraph continuations,
  chapter candidates, and protected OCR markup — accept, reject, or correct.
- **Persistent undo/redo** that survives closing and reopening a project.
  Original OCR output is never overwritten.
- **Book metadata and cover** stored locally with each project for EPUB export.
- **Document-backed export** to Markdown, DOCX, ODT, and EPUB, with warnings for
  unresolved issues and Markdown reader limitations.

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

Many tests use a six-page sample built from the public-domain
[*Galaxy Novel No. 42: The Sex War*](https://archive.org/details/galaxy_novel_number_42_the_sex_war)
(1960) scan. archive.org only serves this file to signed-in users, so:

1. Sign in to archive.org and download
   [the PDF](https://archive.org/download/galaxy_novel_number_42_the_sex_war/galaxy_novel_number_42_the_sex_war.pdf).
2. Save it as `test_inputs\galaxy_novel_number_42_the_sex_war.pdf`.
3. Build the sample, then run the tests:

```powershell
.\.venv\Scripts\python.exe tests\make_galaxy_sample.py
```

The script verifies the PDF's checksum and creates
`test_inputs\galaxy-sample.cbz` from pages 1–6. The full PDF also works as a
real-world input for trying the app.
