# ScanConverter Rebuild: Project Outline

## Purpose and status

Build a new local application for personal use that turns scanned books into
readable, editable EPUBs while keeping the source and uncertain decisions
available for review. This is a fresh project, not an extension or migration of
the older ScanConverter application. The current rebuild is a Windows scanned-book
review prototype using the preferred Marker VLM backend described below.

The existing ScanConverter's `PROJECT_OUTLINE.md`, `README.md`, and source code
are reference material, not proof that the new project meets any requirement.
The decisions and thresholds below are starting proposals for discussion.

### Implemented prototype

- Import PDFs, CBZ/ZIP/RAR/CBR image archives, or folders of PNG, JPEG, or single-frame
  TIFF images, inspect their order and select a page range, and name the project.
  Each named workspace contains a source copy and SQLite database. PDFs render
  one requested page at a time at 200 DPI; existing PDF text layers are not
  used as the transcription. RAR3/RAR5 archives convert to internal CBZ using
  installed 7-Zip, or a verified, automatically downloaded portable copy kept
  inside the project; no system installation is needed.
- Automatically create named `.scanproject` pointer files in the app's
  `projects` folder. Open projects from this central folder instead of
  navigating into individual workspace databases.
- Process pages locally in a separate worker; save each successful OCR result,
  Marker layout, and suggestions together. Reopen a workspace and retry
  incomplete or failed pages; interrupted pages start over.
- Review pages and scans beside Markdown, with text-review and chapter tabs,
  book-wide issue counts, navigation to the next issue, and a book preview tab. Edit page text
  directly with reversible saved changes and retained original OCR. Spelling
  suggestions require a decision and can be replaced with a custom correction;
  Marker-detected headers and footers are removed automatically with reversible
  decisions.
- Review chapter candidates from Marker layout, add, rename, or reposition
  breaks, and preview the assembled text. Accepted chapter titles become Markdown
  H1 headings, promoting matching existing title lines without duplication.
  Dictionary-supported page-boundary word
  joins may be automatic, with ambiguous joins, capitalized or short fragments,
  and stale boundaries flagged; chapter boundaries prevent joins across them.
  Clear lowercase prose and matched unfinished double-quoted dialogue use a
  space across pages instead of an artificial paragraph break. Saved layout
  helps protect non-prose; a clear first-line indent detected during new OCR
  can prevent automatic continuation. Chapter/formatting breaks and ambiguous boundaries
  remain separate. Review controls can explicitly continue or separate
  paragraphs without changing page text.
- Automatically maintain a project-owned `book.md` after all selected pages have
  OCR, refreshing it after saved review and chapter changes. Export Markdown,
  DOCX, or ODT with local Pandoc conversion and actual Heading 1 document styles.
  Missing/failed pages block export; unresolved review items require confirmation.

Automatic removals, chapter classification, and joins are experimental
heuristics and have not met the proposed measured release gates below. The
prototype preserves the original transcription and model responses so decisions
can be reviewed; it does not guarantee OCR or formatting accuracy.

### Not implemented

Dedicated rich-text formatting controls; book metadata and cover editing;
Multi-frame image inputs; reprocessing completed pages;
a dedicated project dashboard, completion, or cleanup; and EPUB export. A
project can be reopened by selecting its `.scanproject` file in `projects`;
the referenced workspace folder is still needed to retain the source and
decisions. Delilah's existing workspace has a project file; other older
workspaces are not automatically registered.

The project-local `Delilah.cbz` contains 189 image pages in the import
inventory. An import/reopen smoke test verified its default project name and
workspace; that test did not evaluate its OCR or full-book review. See
[USER_GUIDE.md](USER_GUIDE.md) for the current workflow and setup.

## The problem

A scanned page is an image of a physical layout, not an ebook paragraph.
Extracting its text is only part of the task: the application must distinguish
prose from page numbers and running headers, preserve headings and paragraph
breaks, and handle words and paragraphs that continue onto the next page. OCR
can also omit, alter, or invent plausible text. A useful result must make those
problems visible and practical to correct, rather than merely produce a file.

## Product principles

1. **Faithfulness first:** preserve the text as written, including historical
   spelling, punctuation, and apparent errors in the source. Never modernize,
   rewrite, or summarize it. OCR corrections should restore what the page
   actually says, not edit the author's text; questionable changes must not
   be made silently.
2. **Local by default:** source images, text, and model requests stay on the
   user's machine. No hosted OCR or analytics in the initial scope.
3. **Free to use:** the application and its required tools, models, and
   dependencies must not require payment, subscriptions, or paid licenses.
   Verify their usage and redistribution terms before including them.
4. **Human control:** show the scan beside editable text and make uncertain
   cleanup and structural changes reviewable.
5. **Recoverability:** a long conversion can be interrupted, reopened, and
   resumed without losing completed work or review decisions.
6. **Evidence over assumptions:** select OCR and cleanup methods through
   repeatable tests, not model promises or the old prototype's defaults.

## Intended workflow

1. Create a project and select a scanned PDF, ordered image folder, or
   ZIP/CBZ/RAR/CBR archive of page images.
2. Preflight the input: report page count, ordering, unsupported entries,
   unreadable pages, selected page range, and local processing requirements.
   The user confirms the ordered pages before processing.
3. Copy the source into a project-owned workspace. Process pages individually;
   show progress, failures, and retry/pause controls.
4. Once every selected page has completed OCR, review the complete book in a
   single WYSIWYG editor beside the scan. Edit text and formatting and resolve
   proposed removals, headings, word joins, and page-boundary changes. Use
   inline issue navigation and the book outline rather than separate review
   and chapter tabs. Identify or replace the cover and edit book metadata.
5. Inspect outstanding issues and export a validated EPUB with a separate
   report. Reopen the project later if needed.

The prototype is a Python desktop application using PySide6 and native file
dialogs, without a browser server. A CLI may later support automation and
diagnostics using the same underlying services. Evaluate the review screen,
Qt licensing, and packaging before finalizing the toolkit.

## Scope for the first usable release

### Inputs

- Image-based PDFs, including PDFs with existing OCR layers; initially render
  pages as images rather than assuming an existing text layer is correct.
- PNG, JPEG, and TIFF images in a single folder; ZIP/CBZ and RAR-based CBR
  archives of those images. Use natural ordering and surface ambiguous or
  duplicate page names. RAR/CBR import uses installed 7-Zip or downloads a
  checksum-verified Windows x64 portable extractor with its upstream license.
  Encrypted, multipart, and linked RAR entries are rejected.
- Reject unsafe archive paths, encrypted or damaged inputs, and unreadable
  pages with actionable messages. Clearly report ignored non-image entries.
- Support an explicitly selected page range and retain original source-page
  numbers. A first-page cover is only a candidate, never an assumption that
  authorizes dropping content.

### Processing and review

- Extract one page at a time with a locally running OCR backend. Keep the
  original source and raw backend result separate from derived text.
- Preserve reading order, paragraphs, headings, and scene breaks. Recognizing
  and preserving italic and bold text is a core requirement; allow users to
  review and correct formatting and flag missing or uncertain styles.
- Remove Marker-detected page furniture automatically, while making those
  removals visible and reversible. Apply conservative dictionary-supported
  cross-page word joins automatically in the book preview; flag ambiguous or
  unsupported breaks and make join decisions reversible. Treat other
  uncertain hyphens, corrections, headings, and joins as review decisions;
  preserve source evidence and the ability to reverse changes.
- Keep failed, missing, unreadable, and unreviewed pages visible. Finishing a
  processing run is not the same as completing a book.
- Allow whole-book text editing and scan-linked issue review in a single
  document, correction of book structure, metadata entry, cover
  confirmation/replacement/removal, and project reopening.
- Provide an issue list with page navigation, the relevant source-image crop,
  surrounding text, and proposed changes. Let the user accept, reject, edit,
  or undo decisions without having to review every page equally.

### Outputs

- EPUB 3 with editable title, author, language, identifier, chapter navigation,
  and confirmed cover when supplied. Validate it with a real EPUB validator.
- Plain text and HTML for inspection, plus a report of failures, warnings,
  excluded content, and unresolved or explicitly accepted issues.
- Keep source images, raw extraction, decisions, and provenance in the project
  workspace; do not embed source pages in the EPUB by default.

### Not in the first release

Cloud services, automatic rights determination, handwriting recognition,
complex tables or multi-column layout, exact visual reproduction, and other
ebook formats. Illustrations and captions need a specific product decision;
until then, detect and report them rather than silently claiming preservation.
Facing-page splitting and multilingual quality are research candidates, not
promised capabilities.

## Planned WYSIWYG book editor

This section is a design proposal, not implemented functionality. The current
Book preview is read-only assembled Markdown; page edits are saved as
raw-coordinate patches, chapter headings and page boundaries are assembled
separately, and `book.md` is derived. EPUB export is not yet implemented.

### Editing workflow

- Replace Book preview with a reflowable, continuously scrolling book editor.
  Edit text as well as formatting without seeing Markdown delimiters. Provide
  simple bold and italic controls, including combined and partial-word styles,
  normal paragraph breaks, intentional line breaks for verse, scene breaks
  such as `* * *`, block quotes for letters or quoted passages, and centered
  text for occasional titles or verse. Part, chapter, and section headings are
  structural controls. Leave fonts, sizes, and page layout to the export style
  and ebook reader; do not add full word-processor controls.
- Move suggested edits and chapter review into the book editor and its issue
  navigator/outline rather than separate tabs or a separate page-text editor.
  Keep review decisions accessible in context alongside the source scan.
- Offer clear **Part**, **Chapter**, **Section**, and **Normal text** actions
  at the current paragraph, plus an outline for navigating the book. Parts
  and sections are optional; ordinary books can have chapters without parts,
  and paragraphs without headings. Sections belong within chapters. Require
  a valid hierarchy and make invalid placement explicit rather than guessing.
- A heading's visible text is its title. Converting an existing paragraph
  into a heading must not duplicate it. Removing its structural designation
  returns the title to ordinary text, not deletion. Renaming a heading edits
  that same visible title. Define explicit behavior for demoting a parent with
  children so no descendants are silently removed or reparented; ask the user
  to resolve an invalid structure.
- Navigate from book text to its source scan and back where provenance exists.
  Distinguish added text or ambiguous cross-page provenance instead of
  pretending it maps to a particular scanned word. Keep the scan beside the
  book editor and follow the text cursor when a source page is known.
  Provide previous/next page controls and a page number under the image so the
  user can browse scans independently when the mapping is unclear or
  inaccurate. Manual browsing must not move the text cursor or change source
  anchors; offer an explicit way to return to following the text. If several
  source pages apply, show that fact rather than implying a unique match.
  Preserve issue navigation and access to source scans. Keep unresolved
  issues and assembly warnings visible rather than hiding them during book
  editing.
- Enable whole-book editing after all selected pages have been processed, as
  the current preview requires. Until then, keep the editor and review locked;
  show page statuses, errors, and retry controls. A failed or interrupted page
  keeps the editor locked until successfully processed; never silently omit
  it. Scans and processing progress can still be viewed. The interface must
  show save/unsaved state, provide undo and redo, and avoid losing changes on
  close or interruption.

### One authoritative editable document

- Keep the source images, original OCR Markdown, and raw model responses
  immutable. Maintain **one** persistent, structured editable book document
  as the source of truth for reviewed text, formatting, and structure.
  All text, formatting, structure, and review actions operate on that same
  document, including after reopening. Do not create a separately edited book
  copy on top of page edits or make `book.md` another source of truth.
- Associate document content and structural anchors with source pages and raw
  OCR spans where possible, and distinguish user-inserted content. A
  paragraph or selection may cross pages, including an automatically joined
  word. A single whole-book edit may affect several pages or a generated page
  boundary. Model and commit such changes as one transaction, preserving
  mappings to all contributing pages rather than assigning text to a page by
  guesswork. Preserve recoverable page-boundary/source markers even when the
  visible boundary is joined or removed.
- Use one shared edit and undo history for text, styles, structure, and
  review actions. Keep review decisions and their provenance inspectable and
  reversible. Undo and redo must restore text, formatting, affected anchors,
  and decision state together. Persist committed undo history so saved
  changes remain reversible after reopening.
- A suggestion, chapter candidate, removal, or join is applied to the same
  document, not a second independently edited layer. Before applying one,
  verify its source revision and that the relevant current text and boundary
  still match. If an edit affects it, mark it superseded or stale and require
  review rather than silently applying it to the wrong text. Unrelated
  decisions must remain intact. Define how restoring or undoing an automatic
  removal or join updates the document without losing later edits.
- Serialize competing changes, detect stale views or concurrent writes, and
  commit a coherent revision atomically. If a change cannot be mapped safely,
  leave saved content unchanged, retain the user's unsaved work, and explain
  how to resolve it. `book.md` and exports remain derived snapshots.
- Target the new document model first for newly created projects. Migration
  of existing workspaces, including Delilah, is deferred; do not silently
  reinterpret or overwrite their existing OCR, decisions, or edits. A future
  migration needs its own mapping and verification plan.

### EPUB structure and export

EPUB 3 supports hierarchical navigation: its navigation document can contain
nested entries, so a table of contents can show parts, chapters, and sections.
The [EPUB 3.3 specification](https://www.w3.org/TR/epub-33/) separates
navigation from the spine's reading order; navigation nesting does not by
itself require every section to be a separate file. EPUB reader presentation
varies, so verify actual behavior in readers.

Export the same saved document used by the editor and review actions, with semantic
headings and navigation that reflect its three named levels without assuming
that a part is always present. Preserve bold, italics, paragraph and intentional
line breaks, scene breaks, block quotes, centered text, and visible titles.
Chapter starts should be identifiable as reading
breaks; exact pagination is controlled by the reader. Choose and test the
XHTML split strategy independently of navigation depth. Preserve the existing
MD, DOCX, and ODT export workflows while adding EPUB as a separate milestone;
validate EPUB output and inspect it in at least two readers.

### Library and feasibility approach

Start with the existing PySide6 stack: Qt's
[QTextEdit](https://doc.qt.io/qt-6/qtextedit.html) and
[QTextDocument](https://doc.qt.io/qt-6/qtextdocument.html) support rich-text
editing, so a new editor dependency is not assumed necessary. Prototype
editing, structure, source mapping, accessibility, and performance on a
complete book before committing to that choice. Qt only supports a subset of
HTML, and its Markdown serialization may change or omit information; do not
repeatedly round-trip the authoritative document through `setMarkdown()` /
`toMarkdown()` and assume it is lossless.

The existing local Pandoc dependency is a candidate for EPUB export, but its
conversion behavior, navigation, metadata, licensing, and validation must be
tested for the chosen document representation. Preserve supported OCR
formatting and scene breaks on import; if input or pasted content cannot be
represented safely, report it and preserve the original rather than silently
discarding it. Decide on an editor or storage alternative only if the Qt
prototype fails these checks.

### Proposed coding plan

The following is an implementation proposal for review, not a description of
existing code. Exact table and module names can change during implementation;
the data and transaction invariants cannot. Build and validate the model
before replacing the existing interface.

#### 1. Document model and project storage

Add a document service (for example, `book_document.py`) and a versioned
document schema in the project SQLite database. Keep `pages.raw_text`, raw
responses, and source images unchanged. For newly created projects, use:

- A document record containing the schema version, current revision, and
  initialization state.
- Ordered blocks with stable IDs: paragraph, part, chapter, section, block
  quote, or scene break. Paragraph and heading blocks contain ordered text
  runs with bold/italic attributes and explicit intentional line breaks;
  centering is a block attribute. A scene break is a structural block, not
  arbitrary exported Markdown punctuation.
- Source references on runs for zero or more original page/text ranges, plus
  an explicit origin for inserted or corrected text. An edited run may have
  several source ranges or none; an association is provenance, not a claim
  that every edited character exactly matches the scan.
- Ordered, non-printing source-page markers with stable IDs, including
  markers inside a paragraph or joined word. Keep them in the model, not as
  visible/exported characters. Track whether their location remains reliable
  or has become ambiguous after edits.
- Review records for spelling, furniture, joins, boundaries, and chapter
  candidates, linked to source evidence and the current document where
  safely mappable. Record status and the expected current content or context;
  an unmappable item remains visible as an issue, not silently discarded.
- One persisted ordered command history and history cursor for all content,
  style, structure, and review changes. Store reversible affected fragments,
  markers, and decision changes rather than an entire book snapshot for each
  keystroke. Keep the current document state authoritative; history supports
  undo/redo rather than acting as an independently edited document.

Define how runs and markers split and merge, and validate ordered IDs,
non-overlapping source ranges where required, valid block structure, and
references within actual OCR pages. Offset calculations in the model use
Python Unicode code-point positions; convert Qt's UTF-16 cursor positions at
the editor boundary, including non-BMP characters. Do not invent a source
page for inserted text, a replacement, or a marker whose location is unclear.

#### 2. Initialize the document after OCR

1. Keep the existing worker's page-by-page OCR persistence and status display.
   The editor remains locked until every selected page is `complete`, in the
   expected order, and the worker is no longer writing.
2. In a single database transaction, verify page completeness and build the
   initial document once. Use raw OCR, current automatic furniture decisions,
   chapter candidates, word joins, and paragraph-boundary rules to establish
   the initial visible text. Materialize accepted automatic changes into the
   document while retaining their evidence and reversible decision records;
   pending suggestions remain unapplied.
3. Parse OCR Markdown into the supported blocks and styles while retaining
   verified mappings back to raw page ranges, including Markdown delimiters,
   escapes, and text spanning page joins. The existing assembly helpers are
   useful behavioral references, but their final Markdown string alone does
   not contain enough provenance to build the model safely.
4. If source markup or a mapping cannot be represented faithfully, retain the
   raw text and expose a specific unresolved issue. Do not silently flatten or
   discard it; keep the affected content protected until it can be resolved
   or represented safely. Roll back initialization on an actual failure and
   explain how to retry. Once initialized, never rebuild the authoritative
   document from OCR on reopen or after a review decision.

Existing workspaces are outside this first implementation. Identify their
schema before writing, and do not automatically initialize or convert them.
Keep their existing data intact and report that migration is not yet
available. A future migration must be a separate, explicitly approved plan.

#### 3. Apply edits and preserve provenance

Expose commands such as replace selection, toggle inline style, change block
type/alignment, and set/remove a structural heading. Each command:

1. Receives the expected document revision and stable position/range. Verify
   the current revision, selection, and relevant content; reject stale or
   invalid input with an actionable error.
2. Calculates the affected blocks, runs, source references, page markers, and
   review items, including both sides of any page boundary. Split runs at
   selection edges, retain unaffected origins and formatting, and mark
   changed or inserted content with accurate provenance.
3. Moves surviving markers deterministically. If a deletion or replacement
   makes a page marker's precise position indeterminate, retain it as
   ambiguous and expose that status; do not infer a precise location from
   neighboring text. Never insert markers into exported text.
4. Mark affected suggestions or joins stale/superseded when their expected
   text, word boundary, formatting context, or boundary relationship no
   longer matches. Preserve unrelated decisions. Validate heading hierarchy;
   refuse a parent demotion that would orphan descendants until the user
   changes them explicitly.
5. In one SQLite transaction, write the resulting document changes, updated
   markers and review states, a reversible history command, and the new
   revision. On failure roll back all of them and keep the user's unsaved
   editor buffer available. After a successful commit, regenerate derived
   outputs separately; a snapshot failure must not pretend the committed edit
   was lost or succeed silently.

A selection may replace or style content across multiple blocks and source
pages. Store it as one user command even if it updates many records. For
typing, group consecutive compatible keystrokes into understandable undo
steps; treat paste, formatting, review decisions, and structural changes as
distinct commands. A new edit after undo clears the redo branch. Persist
history and cursor atomically so undo and redo still work after reopening;
verify preconditions before replay rather than overwriting a newer revision.

#### 4. Review and dictionary integration

Replace the old page-scoped decision paths for new-model projects with
document commands. Accepting a spelling suggestion replaces its verified
current range; rejecting leaves text unchanged. Custom corrections, automatic
removal restore/reapply, join accept/reject, paragraph boundary choices, and
chapter candidate decisions must likewise update the document and decision
state together and be undoable. If later edits make the original operation
unsafe to reverse, surface a conflict instead of overwriting them.

Keep the project dictionary local and case-insensitive as today: marking a
word correct hides matching pending spelling items without changing accepted
or rejected decisions; removing it reveals still-pending matches. Dictionary
changes participate in the same undo history. Rechecking spelling must be
redesigned to target the current document and preserve
existing decisions, rather than invoking the current raw-page recheck and
reintroducing corrected words. Map findings to source pages only when
provenance permits, and discard results or report a conflict if the document
revision changed during the background check. Commit refreshed review items
and their history atomically; do not silently remove earlier user decisions.
Maintain local-only LanguageTool processing and visible failures.

#### 5. Qt editor and scan navigation

- Replace the existing page Markdown editor and review/chapter/preview tabs
  with one `QTextEdit`, a small formatting/structure toolbar, and an issue
  navigator plus book outline. Render the model into a `QTextDocument`; it is
  an editor view, not a separately saved authoritative copy.
- Adapt Qt text, selection, paste, and formatting events into the document
  commands above. Keep an explicit mapping between Qt cursor positions and
  model positions; update it as commands commit. Handle multi-block
  selections, IME composition, keyboard shortcuts, and pasted rich text.
  Unsupported pasted styles must be reported or converted only with the
  user's explicit choice. Do not rely on Qt's Markdown or HTML round trip to
  preserve source markers and review metadata.
- Route Undo/Redo through the persisted command history, not an independent
  Qt undo stack. Prevent signal loops during programmatic updates; keep the
  cursor and selection stable. On save conflict, show the error and retain
  the unsaved buffer for recovery.
- Use a separate selection/highlight layer for suggestions so review colors
  are not saved as book formatting. Keep **A**, **R**, and **Space** review
  shortcuts scoped to the issue controls, never ordinary typing. Provide
  accessible keyboard controls for formatting, issue navigation, and the
  outline.
- Map the caret to source markers/references to follow the scan where
  possible. Debounce image changes. Show uncertain or multiple pages
  explicitly. Previous/next image controls switch to manual browsing without
  changing the document or its anchors; **Follow text** restores tracking.
  Handle missing source images with an explicit error.

#### 6. Export and delivery sequence

Generate `book.md` and exports from a consistent saved document revision,
not from the Qt widget or old page assembly path. Use semantic heading levels
derived from the actual part/chapter/section hierarchy. Test each format's
ability to represent the supported features: in particular, ordinary
Markdown has no standard centered-text syntax and the current Pandoc path
disables raw HTML. If a target cannot faithfully represent a feature, report
the limitation and do not silently flatten it; choose a safe, tested
representation or require a different export format. Keep external resource
loading disabled and preserve atomic export writes.

Deliver in these testable increments:

1. Prototype the Qt editing and source mapping on a representative
   complete-book fixture, including unsupported OCR Markdown and performance.
   Confirm the toolkit choice before depending on its behavior.
2. Add the new schema, initialization, provenance model, transactions, and
   persistent undo/redo; test failures and reopen without a GUI.
3. Implement text, formatting, and structural commands, then integrate review
   decisions, the dictionary, and local spell recheck with revision checks.
4. Replace the interface and add source-follow/manual scan controls. Test
   keyboard/IME input, issue navigation, save conflicts, and OCR gating.
5. Switch existing MD/DOCX/ODT exports to the new document and test
   round-trips and format limitations. Add EPUB export and validation as a
   subsequent milestone, not as an assumed consequence of the editor.

Run focused model and UI tests at each step, then an end-to-end import,
OCR-fixture, edit, review, undo/reopen, and export test. Exercise interrupted
transactions, conflicting edits, cross-page joins, mixed formatting, Unicode,
missing pages, and malformed or unsupported OCR markup. Use project-owned test
files and avoid changing Delilah's existing workspace.

### Acceptance checks before implementation is considered complete

1. Edit and format a passage, resolve a suggestion, save, reopen, undo,
   redo, and verify text, styles, and decisions everywhere, including export.
2. Exercise replacements, insertions, and deletions across page boundaries,
   joined words and paragraphs, inserted content, Unicode and mixed styles.
   Verify source navigation, scan attribution, independent previous/next scan
   browsing and return to follow mode, and safe behavior when the source
   mapping is ambiguous.
3. Apply and undo suggestions, removals, joins, and chapter changes before and
   after nearby edits. Confirm unrelated decisions survive, stale ones are
   surfaced, and no competing view can overwrite newer work.
4. Add, rename, demote, and navigate parts, chapters, and sections, with and
   without optional parents; preserve titles and reject invalid hierarchy.
   Check Markdown/DOCX/ODT output for each supported format and, when
   implemented, nested EPUB navigation, readable structure, formatting,
   validation, and two reader renderings. Explicitly report rather than
   silently drop formatting a target format cannot faithfully represent.
5. Test interruption and reopening around commits, unsaved edits, failed
   saves, incomplete or failed OCR, unavailable source pages, and unsupported
   markup. Verify that review remains locked until every selected page is
   complete and becomes available after a successful retry. Benchmark
   responsiveness and memory on a representative complete book; report
   measured results rather than assuming acceptable performance.

## Proposed architecture

Use Python for the application and processing pipeline. Keep the first design
small and choose remaining libraries after the feasibility work:

- **Desktop interface** currently provides named book projects, progress, and
  side-by-side source/text review using PySide6. OCR runs in a separate worker.
- **Input adapters** validate CBZ/ZIP/RAR/CBR archives, PDF page inventories,
  and single-folder image inventories. PDFium renders PDF pages on demand.
  Archive handling enforces path and resource limits; RAR/CBR inputs stream
  through 7-Zip into project-owned CBZ archives.
- **OCR adapter** accepts a single page and returns raw output and whatever
  text, layout, confidence, or style information the backend actually provides.
  Treat those capabilities as optional, not invented or guaranteed. Backend
  errors and malformed/truncated output remain explicit page failures.
- **Project store** currently uses SQLite and a project-owned PDF or CBZ copy
  (including folder snapshots) for page identities, OCR results, layout, and decisions. Processing-attempt history,
  versioned settings, and input checksums remain planned. `book.md` is a derived,
  automatically refreshed snapshot, not an independently editable source of truth.
  The planned editor replaces the current patch/assembly editing model with
  the unified document described above; it must not add another edit layer.
- **Reconstruction** currently produces a derived book from page text and
  recorded decisions. The planned document model applies review and editing
  operations to one shared book while retaining raw extraction and
  provenance. Do not trust a valid response schema as evidence that
  transcription is faithful.
- **Review and export** operate on the same book representation. Export reads
  the reviewed result, never an independent cleanup path. The current MD/DOCX/ODT
  exports use the preview assembly with H1 chapter titles; document conversion
  uses project-local bundled Pandoc without accessing external image resources.

### Target hardware

The primary target is the computer used to develop this project. At planning
time it reports an Intel Core Ultra 7 258V processor (8 cores), approximately
31.5 GiB of installed memory, and Intel Arc 140V graphics. Benchmark locally
on this machine, including CPU performance, memory, disk use, and any supported
GPU acceleration; do not assume the OCR or model backend supports the GPU.
Record the actual configuration and software versions with each benchmark.

### State and recovery invariants

- Commit each page's result and its status together; report it complete only
  after durable storage succeeds. Interrupted or failed attempts can be retried
  without duplicating pages or erasing earlier results and decisions.
- Reprocessing creates a new extraction revision. Decisions tied to changed
  text are marked stale and require review, not silently applied to new text.
  Changes to source pages or processing settings invalidate affected derived
  results, not unrelated pages.
- Assemble pages in the confirmed source order, including explicit placeholders
  or blocking issues for missing pages; never silently omit failures.
- The default final export is blocked by missing/failed pages and unresolved
  blocking review items. A deliberately incomplete export, if offered, must be
  explicitly requested, prominently labeled, and enumerate exclusions in its
  report. Warnings accepted by the user remain visible in that report.
  For the current MD/DOCX/ODT prototype, all selected pages must have OCR, but
  unresolved review items and assembly warnings can be explicitly acknowledged
  before exporting the current text. No review decision is changed by export;
  an export report and validated EPUB output remain planned.
- Preserve enough versioned settings and input checksums to reproduce a result
  and diagnose failures. Do not retain unnecessary model prompts or source
  content in general-purpose logs.

## What to learn from the prototype

- The previous notes report usable local DeepSeek-OCR transcription, but also
  OCR errors and loss of italics. Its model/prompt choices are candidates for
  re-evaluation, not requirements or proven current capabilities.
- The prior Scribe.js experiment reported word-level style information on one
  page; broader accuracy and license compatibility remain unverified.
- The old outline alternates between plain text and structured model responses,
  and between deferred review and per-page confirmation. Decide one explicit
  contract and review policy based on actual backend results.
- The existing reconstruction includes automatic hyphen joining and header
  heuristics. Measure their false removals and joins before reusing their ideas;
  start the rebuild with conservative, inspectable decisions.
- The old README describes EPUB export as unfinished and notes failed pages can
  be omitted from derived text. The rebuild must make completeness explicit.
- Use the old fixture pages and tests as references where their use is
  authorized, but do not copy code or assume old tests establish new quality.

## OCR and formatting candidates

### Preferred solution: Marker VLM mode

Use **[Marker](https://github.com/datalab-to/marker) in `vllm` mode** with
Surya 2.5 as the preferred local OCR approach in the current prototype.
On the CPU-only Windows test machine, Marker used a local llama.cpp server;
the mode name does not mean the NVIDIA vLLM backend was used. Keep all source
pages and inference local.

The initial test used Marker 2.2.1, Surya 0.24.1 and Surya 2.5 on pages 5-7 of
the project-local test PDF, rendered at 2x. On the target Core Ultra 7 258V:

| Page | OCR time |
| --- | ---: |
| 5 | 49.4 seconds |
| 6 | 52.7 seconds |
| 7 | 60.2 seconds |

Initialization took 3.7 seconds. Sampled processing used about 85-86% of
total logical CPU capacity, with a peak process-tree working set of 2.26 GiB.
The user judged the speed acceptable and the accuracy good. Manual inspection
showed that the output retained the page 5 chapter number and the italic
passage and titles on page 6, while removing the tested page numbers and
running headers. This is a small, qualitative test, not a measured accuracy
or formatting score; bold, other layouts, and false removals need broader tests.

The [VLM benchmark report](benchmarks/marker-vllm-test/results.json) and
page outputs ([5](benchmarks/marker-vllm-test/output/page-005.md),
[6](benchmarks/marker-vllm-test/output/page-006.md),
[7](benchmarks/marker-vllm-test/output/page-007.md)) are kept separately
from the application and other tests. On Windows, Surya's automatic server
launcher failed; the successful benchmark and current application explicitly
manage a local llama.cpp server. Packaging and model and dependency license
terms still require review.

Marker's default removal of page furniture must not make potential source
content irretrievable or invisible. The prototype retains source pages, raw
inference responses, and the original transcription; automatic removals are
visible and reversible without requiring approval on every page. Detection can
be wrong and needs broader evaluation.

The prototype records Marker's layout and uses section-header blocks as
chapter candidates. Standalone numbers and explicitly numbered chapter
headings are accepted when safely mapped to source text; other candidates
require review. Users can add or reposition breaks within a page, and chapter
boundaries prevent cross-page word joins. On the sample's page 5, a real OCR
run captured the chapter number as a Marker section-header candidate with
coordinates. This single case does not establish accuracy on other books.
The prototype cannot reprocess a completed page or regenerate its layout.

### Other candidates and comparisons

- **Marker fast/Indra:** the same pages took 2.01-3.18 seconds each, but
  the clean output lost the chapter number and page 6 italics. The chapter
  number was also absent when headers and footers were retained. See the
  [fast-mode benchmark](benchmarks/marker-test/results.json).
- **[Chandra 2](https://huggingface.co/datalab-to/chandra-ocr-2):** the
  separate CPU bfloat16 benchmark took 238.78 seconds on the shared page 5;
  its output retained the chapter number. This was a benchmark-only
  configuration, not the application's default. Review its model license and
  output terms before wider use.
- **[Scribe.js](https://github.com/scribeocr/scribe.js/blob/master/docs/guide.md)**
  and **[Tesseract legacy](https://tesseract-ocr.github.io/tessapi/4.0.0/a02346.html)**
  remain possible comparison or formatting-detection candidates. Scribe needs
  a JavaScript bridge and AGPL-3.0 license review; its Tesseract-based approach
  is related to, not independent of, Tesseract.

Verify dependency licenses and redistribution terms before including any
backend. Compare candidates on the same reference pages when practical.

If no single engine provides acceptable transcription and style recognition,
test a separate formatting-detection pass alongside OCR. Align detected styles
with the recognized text and flag uncertain matches for review; do not assume
the combined result is reliable without measurement.

## OCR cross-checking and correction

- Evaluate running two different local OCR engines on every page, aligning
  their output, and flagging substantive disagreements, including missing
  words, for closer inspection. Retain both outputs and the primary engine's
  formatting. Engine agreement alone does not establish correctness.
- Compare that approach with targeted second passes on suspicious regions.
  Benchmark errors found, false corrections, review workload, processing time,
  and resource use before deciding whether a full second pass is the default.
- For a candidate correction, use page coordinates to inspect the relevant
  image crop with surrounding context. Evaluate an independent local OCR
  engine or vision model as a checker; it should read the source, not rewrite
  the passage. Context and model-reported confidence alone are not proof.
- Permit automatic corrections only for narrowly defined cases whose reliability
  has been measured on held-out reference pages. No automatic change if the
  crop, alignment, or checker is unavailable or inconclusive. Queue ambiguous
  cases for review, including when a second engine or model fails.
- Record original and replacement text, source location, evidence, and decision
  for every correction. Make automatic changes visible and reversible; preserve
  formatting and source wording. Recheck decisions when the underlying OCR
  revision changes.
- Add page-level checks for missing lines or larger omissions: comparing
  suspicious words alone cannot establish that all source text was captured.

## Evaluation plan and release gates

1. **Create a reference set:** select at least 20 pages across at least two
   legally usable books, including consecutive page boundaries, cover/title
   pages, headers, paragraph breaks, intentional hyphens, italic, bold, combined
   styles, ordinary text, and degraded scans. Record source/page IDs and
   limitations; manually transcribe the text and annotate the features being
   measured. Reserve some pages from tuning.
2. **Benchmark candidates on the same pages and hardware:** report character
   error rate (edit distance divided by reference character count, with a
   documented normalization policy), missing/extra text, paragraph and
   heading errors, and style precision and recall for italic and bold spans,
   including falsely added and missed formatting. Record per-page time,
   failures, retries, peak memory, model/version, and settings. Report actual
   numbers and examples; do not equate confidence scores with accuracy.
3. **Test reconstruction separately:** use labeled examples to measure false
   removal of body text and incorrect joins, including page boundaries and
   intentional hyphens. Track both incorrect automatic changes and review
   workload. Measure correction precision and errors fixed, including names,
   numbers, historical spellings, and character confusions. Compare full-page
   dual OCR with targeted checks; no uncertain change should be silently
   applied.
4. **Test a vertical slice:** ingest a short page range, extract, review, edit,
   reopen, export, validate the EPUB, and compare its content with the approved
   text. Exercise interruption during writes, retry, stale decisions, and a
   failed page. Verify the incomplete-export gate and report.
5. **Test a full book:** run an authorized representative book end to end,
   including interruption/resume, review effort, elapsed time, disk use, and
   memory. Inspect the EPUB in two readers and run an EPUB validator.

Agree on numerical quality and performance targets after the first baseline
and with the user; until then no OCR engine or automatic cleanup rule is
approved solely for meeting an invented threshold. Zero silent missing pages
and zero unreported blocking failures are hard release requirements.

## Proposed milestones

1. **Define and measure:** initial qualitative OCR comparisons are complete;
   expand the reference set and measure accuracy, formatting, and resources
   across multiple books.
2. **Minimal end-to-end slice:** workspace creation, PDF/archive/folder ingestion, extraction,
   persistence, review, direct Markdown page editing, resume, saved book Markdown,
   and MD/DOCX/ODT export exist. Validated
   EPUB export remains to be built and tested.
3. **Trustworthy reconstruction:** reversible page furniture, page-boundary
   word joins, and chapter candidates/manual breaks exist as uncalibrated
   heuristics. Conservative cross-page paragraph continuity is implemented;
   add broader provenance and explicit
   export gates, then validate against labeled reference cases.
4. **Usable book workflow:** complete the desktop UI, source formats,
   the unified WYSIWYG editor and three-level book structure, metadata/cover
   handling, reporting, and a full-book interrupted/resumed acceptance run.
   Document free local setup, offline model installation, disk requirements,
   expected processing times, limitations, and recovery.

Each milestone must leave a demonstrable workflow and testable acceptance
results. Do not build an elaborate pipeline before the OCR and review loop
has shown it can produce a useful book.

## Decisions to make together

- Which input formats and operating systems are essential for the first usable
  release, and should all source types be available from day one?
- Which sample books may be used, and what accuracy, review time, and
  processing time would make the application useful on the target computer?
- How much manual page review is acceptable? Does a PySide6 review-screen
  prototype meet the workflow, packaging, and licensing needs?
- Must illustrations and captions be preserved in the first release? How
  should the app handle pages where italic or bold detection is unavailable?
- Should partial exports be supported at all, and if so, how prominently
  should missing pages and accepted unresolved issues appear to readers?
- Which languages, packaging method, and project retention controls matter
  initially? Which free local model dependencies and licenses are acceptable?
