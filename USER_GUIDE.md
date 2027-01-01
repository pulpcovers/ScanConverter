# ScanConverter user guide

ScanConverter is a local Windows prototype for transcribing scanned books and
reviewing the results beside the original pages. It supports whole-book editing,
formatting, issue review, persistent undo/redo, and Markdown/DOCX/ODT/EPUB export.
OCR and formatting can be wrong; check them against the source scans.

## Setup (Windows)

Requires 64-bit Windows, Python 3.10 or later, and an internet connection for
initial setup. OCR runs locally on the CPU using a project-owned llama.cpp
server and Surya model. The worker and server run at Windows low CPU priority
so they yield to higher-priority work. This is not a CPU usage limit: OCR can
still use idle CPU capacity and affect memory, disk, or thermal resources.
The tested model files total about 1.3 GiB; model inference and source pages
stay on this machine. GPU acceleration has not been validated.

From the project directory in PowerShell, install Python dependencies:

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Place the official [Surya 2.5 GGUF files](https://huggingface.co/datalab-to/surya-ocr-2.5-gguf/tree/main)
at `models\surya-2.5\surya-2.5.gguf` and
`models\surya-2.5\surya-2.5-mmproj.gguf`. Their SHA-256 checksums are:

```text
surya-2.5.gguf         45fa3e587cf5a475f06e949fbe40e67b759dbcee1830e7effbcb172445d4b6bf
surya-2.5-mmproj.gguf  f245dbf784cf73683a273a37fefae0d0d7983b083a5d2fecf9309476f861f659
```

Download and verify the official
[llama.cpp b13267 Windows x64 CPU release](https://github.com/ggml-org/llama.cpp/releases/tag/b13267)
and extract it under `tools\llama`, so that
`tools\llama\llama-server.exe` and its accompanying DLLs are present. The
tested ZIP's SHA-256 is
`d1ece60cfb215e689e3e75bbfafd9e12f32a063d293e1a8b319710325bc30d01`.
Verify downloads using `Get-FileHash -Algorithm SHA256 <path>` before use.

Spelling suggestions use the offline
[LanguageTool 6.6 distribution](https://languagetool.org/download/LanguageTool-6.6.zip)
and a Windows x64 Java 21 JRE. Extract LanguageTool so that
`tools\LanguageTool-6.6\languagetool-server.jar` exists, and extract a portable
[Temurin 21 JRE](https://github.com/adoptium/temurin21-binaries/releases) so its
`bin\java.exe` is one directory below `tools\java`. Only one JRE directory
should be present there. The tested archives have these SHA-256 checksums:

```text
LanguageTool-6.6.zip  53600506b399bb5ffe1e4c8dec794fd378212f14aaf38ccef9b6f89314d11631
Temurin 21.0.13.1+2  e15ee1e54a5a3b38027a09cedfa87bc3348d7dd3ce50866dd3d9671d7fffc6c1
```

The app starts LanguageTool locally, without public server access or cloud
proofreading, and stops it when processing finishes. Review
[Surya's model license](https://huggingface.co/datalab-to/surya-ocr-2.5-gguf)
and dependency terms before use or redistribution. The model and code have
separate terms; PySide6 is offered under LGPL/commercial terms.

Launch the app:

```powershell
.\.venv\Scripts\python.exe app.py
```

## Import and process

1. Choose **Import > PDF or archive...** or **Import > Image folder...**.
   Check the page order, ignored entries, and inclusive page range. Confirm
   the project name and import.
2. Select **Process / retry pages**. Processing runs in a separate local
   process; successful pages and their OCR results are saved individually.
   The status identifies failed pages; select one in **Pages** to read its saved
   error. Use **Process / retry pages** to retry them without reprocessing
   completed pages. Closing during processing asks for confirmation; completed pages
   remain saved and the interrupted page starts over on retry.
3. Editing is locked until all selected pages are complete. Once ready, edit
   the whole book beside the source scan.
4. To continue later, choose **Open project** and select its `.scanproject`
   file from `projects`. Projects are not automatically reopened on launch.
   Use **Process / retry pages** to resume unfinished work.

## Book metadata and cover

Choose **Book metadata...** after importing or opening a project. You can do
this before OCR is complete. Enter a title, authors, language, publisher,
publication date, description, rights, identifier or ISBN, and subjects or
genres. Enter multiple authors and subjects one per line. All fields are
optional while preparing the project. EPUB export requires a title and valid
BCP 47 language tag; a publication date, if entered, must be YYYY, YYYY-MM,
or YYYY-MM-DD.

Use **Choose cover...** to select a single-frame PNG or JPEG up to 100 MiB and
100 million pixels. The dialog shows a preview; **Remove cover** clears the
selection. Choose **Save** to store the metadata and a copy of the cover in the
project database, or **Cancel** to discard changes. The original cover file is
not needed after saving. If another window changes the metadata while the
dialog is open, your inputs remain available to copy before cancelling and
reopening it.

Metadata changes are separate from the book editor's undo/redo. Metadata and
the cover are used for EPUB export but are not yet included in Markdown, DOCX,
or ODT.

## Edit and navigate

Edit directly in the book text. Typing saves automatically after a half-second
pause; changes since the last save could be lost if the app or computer crashes.
Pending typing is saved before commands, export, opening another project, and
closing. Typing within one pause is grouped for Undo. **Undo** and
**Redo** persist after reopening. In the editor, use Ctrl+Z to undo and Ctrl+Y
or Ctrl+Shift+Z to redo. Undo and Redo keep your place in the book where
possible. On the first opening of a project created
with the previous history format, its existing undo/redo history is cleared;
the saved book and review decisions are unchanged. Use the formatting controls for bold,
italic, parts, chapters, sections, normal text, quotes, centering, and scene
breaks. Select a **Book outline** entry with a click or Enter to navigate to
that heading. Enter starts a paragraph; Shift+Enter inserts a single line
break. Typing in the blank line between paragraphs creates a new paragraph.
Backspace at the start of a paragraph joins it to the previous one, adding a
space only when needed. Protected blocks and scene breaks cannot be joined
this way.
Pasted or dropped content is plain text; the app asks before discarding
rich-text formatting from other applications. Text copied or dragged within
the editor is inserted without asking.

On new imports, supported OCR heading and emphasis markup becomes formatting
in the book. Headings without an accepted chapter classification retain their
visual level but do not appear in the outline or EPUB contents until you mark
them as a part, chapter, or section. If OCR mistakenly marks ordinary prose
as a heading, place the cursor there and choose **Normal text**. Existing
saved books are not automatically re-imported or changed.

Use the page list, **Previous scan**, and **Next scan** to browse the source
independently. **Follow text** resumes scan tracking at the cursor when a
source page is known. Selecting an issue also resumes following and shows its
source scan when known. Source associations can be approximate or unavailable,
especially for inserted or changed text.

If saving an edit fails, the status reports unsaved text and retains the
editor buffer. Correct the problem or use **Reload saved** to discard the
buffer after confirmation. Other actions are restricted until it is resolved.

## Review issues

Select an issue to see its text and source where available. Issues appear in
book order when mapped; unlocatable items appear last. **Next issue**, or
Space while the issue list has focus, cycles through visible pending items.
**Accept**, **Reject**, and **Mark word correct** advance to the next visible
pending issue, wrapping around. A and R in the focused issue list accept or
reject; these shortcuts do not apply while editing text.

- **Spelling:** accept or reject a suggestion, or choose **Custom
  correction...** to enter a replacement starting from the original OCR text.
  Adjacent punctuation preserves the suggestion; edits that change or join the
  flagged word mark it stale.
  Some findings have no proposed replacement. **Mark word correct** adds a
  word to the project dictionary, hiding matching pending suggestions.
  **Project dictionary...** edits the list, one word per line. Matching ignores
  case and treats straight and curly apostrophes alike. Removing an entry
  reveals still-pending occurrences; saved decisions are not changed.
- **Removals and headings:** automatic header/footer removals and chapter
  candidates are heuristics. Check the scan; reject a removal to restore it
  where safely mapped. Text inserted at a removal's position appears after the
  restored header or footer; edits crossing that position can make it unsafe
  to restore automatically. Selecting **Part**, **Chapter**, or **Section**
  classifies a heading for the outline and EPUB contents. In older projects,
  this can also interpret a supported protected OCR heading while preserving
  its bold and italic formatting.
- **Unsupported markup:** affected content is protected. Select the issue to
  see a preview and reason, and choose **Keep markup as literal text** when
  appropriate. Some items cannot be mapped safely and require manual review
  against the source rather than an automatic decision.
- **Page boundaries:** inspect both sides and the source scan. For a linked
  split word, use **Join word** or **Keep split**; resolving the join also
  resolves its boundary warning. For a safe paragraph seam, **Continue
  paragraph** joins the paragraphs with a space, while **Separate paragraphs**
  inserts or keeps a paragraph break. The app may relocate an edited word
  join; check the highlighted text before deciding. If no join can be applied,
  **Mark resolved** marks the warning reviewed without changing the text.
  Unsafe structure, protected markup, ambiguous sources, or stale boundaries
  may prevent an automatic change; review those manually. These decisions
  support undo/redo.

**Recheck issues** checks the saved book locally for spelling and page-ending
word joins, and revalidates chapter, removal, boundary, and protected-markup
issues using the current book and saved OCR evidence. It removes issue records
that can no longer be mapped, including records of earlier decisions; this does
not reverse their text or formatting changes. Safely identifiable findings can
be rediscovered. Pending spelling findings are checked again; a custom
correction is retained if its finding is still reported. Protected markup
remains protected, and its text is not spellchecked until resolved. If the
check is running, editing and review actions are temporarily disabled; you
can still navigate the book and scans. If another window changes the project,
the check cannot be saved and reports an error. Recheck changes, including
removed records, can be undone.

## Export

After processing and reviewing the book, choose **Export** and select
**Markdown**, **Word document**, **OpenDocument**, or **EPUB 3**. Choose a destination
and filename. The export uses the saved whole-book revision, including edits,
formatting, headings, quotes, and scene breaks; it does not change the original
OCR. Export is unavailable while processing, rechecking issues,
or resolving unsaved text.

Pending or stale review issues prompt for confirmation. Protected OCR markup
must be resolved before export. If the document changes while the save dialog
is open, reopen the project and try again. Conversion errors are reported and
do not replace an existing destination.

Markdown uses inline HTML for bold, italic, line breaks, and some empty or
centered blocks. The app warns when these are present: readers that disable
HTML may not render them faithfully, and readers may collapse repeated
whitespace. DOCX and ODT conversion uses the locally installed Pandoc
dependency.

EPUB export includes the saved metadata, optional cover, and a table of
contents based on part, chapter, and section headings. It uses the entered
identifier when present; otherwise, the first export attempt after choosing a
destination stores a stable generated identifier in the project for future
exports. Cancelling the save dialog does not create one. Empty headings cannot
be used for EPUB navigation. Check the finished book in your intended reader:
formatting and navigation can vary between readers.

## Input formats

- **PDF:** pages retain their original document numbers and order. The owned
  PDF is rendered at 200 DPI, one requested page at a time, for display and
  OCR; an existing text layer is not used as the transcription. Encrypted or
  unreadable PDFs are rejected.
- **CBZ / ZIP:** PNG, JPEG, and TIFF entries use natural filename ordering
  (for example, page2 before page10). Non-image entries are listed in preflight.
  macOS metadata (anything under `__MACOSX/` and `._` files) is listed as
  ignored in archive and folder imports, never as pages.
- **RAR / CBR:** single-volume RAR3 and RAR5 image archives use the same
  ordering and preflight, then convert to the project's internal CBZ.
  Encrypted, multipart, and linked entries are rejected. Archive comments are
  ignored. Each archive is extracted in one sequential pass, so large solid
  archives import without re-reading the archive for every page.
- **Image folder:** PNG, JPEG, and TIFF files directly inside the selected
  folder use the same natural ordering. Subfolders and non-image files are
  listed as ignored and are not copied; linked files are rejected.
- **Limits:** PDF and uncompressed archive/folder image inputs have a 4 GiB
  size limit, individual image files 100 MiB, and rendered/decoded pages
  100 million pixels. Unsafe paths, encrypted ZIP entries, and duplicate
  archive names are rejected. Unreadable images and PDF rendering errors
  become explicit page failures. Split multi-frame images, including
  multi-page TIFFs, into separate files before import.

RAR/CBR import first looks for an installed RAR-capable **7-Zip** on PATH or in
standard Windows installation folders. If none is found, the app downloads
the official [7-Zip 26.06 release](https://github.com/ip7z/7zip/releases/tag/26.06),
checks pinned SHA-256 hashes, and uses `7zr.exe` only to unpack the full portable
extractor. The installer is never executed; no administrator access or system
installation is needed. The tools and license remain inside `tools\7zip\26.06`
and are reused, with binary hashes checked before reuse. Automatic setup supports
Windows x64 and requires internet access on first use; subsequent imports work
offline. Download, integrity, and extraction failures are shown as import errors.
Review the [upstream licensing terms](https://www.7-zip.org/license.txt)
before redistributing downloaded tools.

## Project files and limitations

Import creates a workspace with `project.sqlite3` and an owned `source.pdf` or
`source.cbz`. ZIPs are copied as `source.cbz`; RAR/CBR archives and image
folders are converted to that archive using their supported images. The
original input can be moved or removed after a successful import. The
database contains page results and the authoritative whole-book document,
review decisions, and history; raw OCR is retained separately from edits.

The named `.scanproject` file is a pointer to the workspace database, not a
backup of it. Back up the entire workspace and the pointer together while the
app is closed. If the database moves, update the pointer's database path;
relative paths are resolved from the pointer's directory. Old page-based
projects are not automatically migrated.

An older `book.md` or legacy export does not reflect edits made in the current
editor; use **Export** to create a new document-backed file.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

GUI integration tests use `test_inputs\galaxy-sample.cbz`, rendered from
pages 1-6 of the public-domain
[Galaxy Novel No. 42 PDF](https://archive.org/download/galaxy_novel_number_42_the_sex_war/galaxy_novel_number_42_the_sex_war.pdf).
archive.org may require sign-in. Save the PDF as
`test_inputs\galaxy_novel_number_42_the_sex_war.pdf`, then run:

```powershell
.\.venv\Scripts\python.exe tests\make_galaxy_sample.py
```

The script checks its checksum and creates the sample. The integration tests
use fake OCR results; they do not measure OCR quality. Export tests cover both
the current document-backed formats and the legacy export code.

See the [project outline](PROJECT_OUTLINE.md) for status and roadmap and the
[developer guide](DEVELOPMENT.md) for persistence and implementation details.
