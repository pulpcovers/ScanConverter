# ScanConverter: project outline

## Purpose

Build a local application that turns scanned books into readable, editable
ebooks while keeping the original scans and uncertain decisions available
for review. Faithfulness to the source, human control, and recoverability take
priority over automatic rewriting. See the [user guide](USER_GUIDE.md) for
setup and current operation and the [developer guide](DEVELOPMENT.md) for
implementation contracts.

## Current status

The Windows prototype supports importing a PDF, CBZ/ZIP/RAR/CBR archive, or
folder of page images; choosing a page range; and processing pages locally with
Marker VLM / Surya 2.5 through a managed llama.cpp server. Each completed
page's OCR, response, layout, and suggestions are saved. Failed or interrupted
pages can be retried; completed pages are not reprocessed.

After all selected pages complete, the PySide6 interface opens a single editable
book beside the source scan. It supports text edits, bold and italic styles,
parts, chapters, sections, quotes, centering, scene breaks, outline navigation,
and persistent undo/redo. Issue review includes spelling, automatic removals,
chapter candidates, word joins, paragraph boundaries, and unsupported markup.
The project dictionary and spelling recheck operate on the current document.
Issues are ordered by book location when known.
Supported OCR heading and emphasis markup becomes document formatting on
import. Unclassified headings keep their visual level without being added
to navigation; unsupported markup remains protected for review.

Project-level book metadata and an optional PNG/JPEG cover can be edited before
or after OCR. The cover and metadata are stored with the project and used for
EPUB export; Markdown, DOCX, and ODT do not yet include them.

The current document can be exported to Markdown, DOCX, ODT, and EPUB 3 from a saved
revision. Export warns about unresolved review items, blocks protected OCR
markup, and keeps the existing destination if conversion fails. Markdown uses
HTML for some formatting and may not render faithfully in readers that disable
HTML. EPUB includes a nested table of contents, book metadata, and the optional
cover; it requires a title and valid language tag.

The SQLite document is authoritative. Original OCR and source pages remain
separate; source associations can be approximate or unavailable after edits.
Unsupported markup stays protected until resolved. Decisions and heuristics
can be wrong, so users must check them against the scans.

Legacy `book.md` files and legacy Markdown/DOCX/ODT exports do not contain
subsequent whole-book edits; use the current editor's Export control. A completion
dashboard, project cleanup, and migration of old page-based projects are not
implemented.

## Product principles

- **Faithfulness:** preserve source wording, spelling, punctuation, and
  formatting where possible. Do not silently modernize, summarize, or rewrite.
- **Local processing:** keep source images, text, OCR, and spelling checks on
  the user's machine. Tools, models, and Python packages are downloaded for
  setup; RAR support may download a verified 7-Zip tool on first use.
- **Human review:** show the scan beside the text, preserve evidence and
  reversible changes, and surface ambiguous or unsafe operations.
- **Recovery:** retain completed pages across interruptions, keep committed
  document history across reopen, and report conflicts without discarding the
  unsaved editor buffer.
- **Evidence:** measure OCR and reconstruction quality rather than treating a
  successful run or model confidence as proof of accuracy.

## Supported workflow and boundaries

1. Import an image-based PDF, a supported image archive, or an image folder.
   Review page order and select the range before the app creates a workspace.
2. Process pages in a separate worker. Editing remains locked until every
   selected page is complete. Retry failed pages rather than silently omitting
   them.
3. Edit and review the whole book. Navigate between the text, issue list,
   outline, and scans. Save decisions in the same document and history as
   edits; do not overwrite raw OCR.
4. Reopen using the project's `.scanproject` pointer and keep the referenced
   workspace with its database and source copy. Legacy page-based projects
   are not automatically migrated.
5. Export the saved document to Markdown, DOCX, ODT, or EPUB.

Supported images are PNG, JPEG, and single-frame TIFF. PDFs are rendered as
images rather than using an existing text layer. Preflight rejects unsafe,
encrypted, oversized, or unsupported input; exact limits and RAR setup are in
the [user guide](USER_GUIDE.md#input-formats).

## Architecture and invariants

- `core.py`, `archive_tools.py`, and `project_files.py` handle input,
  project files, page state, and source storage. `worker.py` runs page OCR.
- `book_import.py` initializes the source-aware book after all pages complete.
  `book_document.py` owns document edits, review commands, revisions, and
  persisted history; `book_spellcheck.py` rechecks a saved snapshot.
  `whole_book_ui.py` displays and edits that document.
- Source-page markers and run provenance must survive edits where possible;
  ambiguous or inserted content must not be presented as an exact scan match.
  Review decisions must check current content and fail or become stale rather
  than silently alter the wrong passage.
- Commit page results and document revisions atomically. Detect conflicting
  writes, retain the editor's unsaved buffer on failure, and keep new edits
  after undo from replaying an obsolete redo branch.
- Do not regenerate the authoritative document from OCR on reopen or use a
  legacy page-editing or export path as a second source of truth.

## Remaining roadmap

1. **EPUB hardening:** validate representative books and inspect rendering and
   navigation in multiple readers. Improve accessibility metadata and
   reader-specific compatibility as needed. Plain-text/HTML inspection and a
   report of unresolved issues remain future delivery goals.
2. **Reliability and usability:** exercise end-to-end import, OCR, review,
   editing, reopening, undo/redo, and export; improve handling of unmapped and
   stale issues, interrupted work, performance, and ambiguous source anchors.
   Preserve existing data when introducing any future project migration.
3. **OCR evaluation:** measure transcription, omitted text, formatting,
   false furniture removals, and false joins across multiple books. Compare
   alternative or targeted second-pass OCR only with measured accuracy, cost,
   and license evidence.

Illustration/caption handling, languages, partial exports, packaging, and
project-retention controls remain product decisions. Cloud services,
handwriting recognition, complex tables or multi-column layout, and exact
visual reproduction are outside the initial scope.

## Validation and release criteria

- Maintain a reference set of at least 20 pages across two legally usable
  books, including page breaks, headings, intentional hyphens, italic and
  bold passages, and degraded scans. Reserve pages from tuning.
- Measure character errors, missing/extra text, paragraph and heading errors,
  style precision/recall, incorrect automatic removals and joins, review
  workload, timing, memory, and failures. Agree on numerical targets after a
  baseline; the current small OCR sample is not a quality guarantee.
- Verify cross-page edits, source following, Unicode, formatting, review
  conflicts, failed pages, interrupted writes, and save/reopen/undo/redo.
  There must be no silently omitted pages or unreported blocking failures.
- Compare exported content and structure with the reviewed document, validate
  EPUB, and exercise an interrupted and resumed full-book workflow.

An early CPU-only Marker VLM test took approximately 49-60 seconds per page
on three sample pages. It was qualitative, not a measured accuracy or
formatting evaluation; performance and OCR quality vary by book and hardware.
