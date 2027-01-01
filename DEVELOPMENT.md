# Developer guide

This guide describes the current persistence and editing contracts. Preserve
these contracts when refactoring; it is not a proposed replacement architecture.
See the [User guide](USER_GUIDE.md) for setup, user workflows, and the test command.

The current interface is in [whole_book_ui.py](whole_book_ui.py), backed by
[book_document.py](book_document.py), [book_import.py](book_import.py), and
[book_spellcheck.py](book_spellcheck.py). [core.py](core.py) handles project
storage and page processing, [worker.py](worker.py) runs OCR, and
[project_files.py](project_files.py) owns the lightweight project pointers.
[book_exports.py](book_exports.py) implements document-backed export as well as
the separate legacy exporter. [publication_metadata.py](publication_metadata.py)
stores project-level bibliographic metadata and an optional owned cover.
[epub_export.py](epub_export.py) packages EPUB 3 from a document and metadata
snapshot.

`app.py` launches `whole_book_ui.py`. New desktop projects opt into the
source-aware `book_document.py` model and initialize it after all selected OCR
pages complete. `book_import.py` preserves raw OCR, source references and
review data. Existing projects are never automatically converted.

The initializer and OCR/spelling workers use an exclusive project lock. The
initializer checks eligibility and page completeness under a SQLite write
transaction, creates the document once, and loads the saved document on later
calls. Original OCR remains unchanged. It carries forward source markers,
decisions and boundary warnings; suggestions without a verified current
position remain unmapped. Unsupported or unmappable Markdown is retained in
protected blocks with review issues instead of being silently flattened. The
importer converts supported OCR headings into visual heading levels when no
accepted chapter classification exists. Visual headings do not imply a
part/chapter/section or an outline entry. Documents containing them use model
version 4; older documents remain readable. The first opening or edit of a
project with the previous history format clears its undo/redo history in a
write transaction, without changing its saved book. Existing
saved documents are not automatically re-imported. The `.ocr-worker.lock`
file is a persistent lock target, not a stale
lock indicator; the operating system releases the lock when its owner exits.
Source-piece offsets are indexed for Markdown rendering, and page assembly
tracks its current length instead of repeatedly rebuilding the assembled text.

After initialization, legacy editing, raw-page spelling rechecks, and legacy
export are blocked to prevent divergent edits. Document commands support
cross-block edits, formatting, dictionary, and safely mapped spelling, removal,
join, chapter and paragraph-boundary decisions. Unmapped and stale items remain
visible; a stale word join may be remapped from the page boundary before a
decision is applied. Boundary warnings with identifiable
adjacent pages are located from the current page marker and source-bearing text
on both sides, including warnings saved before structured page metadata existed.
Only ordinary unprotected, uncentered paragraphs with a verified separator can
be continued or separated. Pending/stale word joins must be resolved first;
accepted joins must be split before inserting a paragraph break. Word-join
decisions resolve linked "word join needs review" warnings, and rejected joins
retain their fragment mapping when paragraph separators change. Commands update
the book document and history, never legacy boundary tables or raw OCR. A
pending boundary warning may also be marked resolved without changing text.
Accepted removal anchors stay before text inserted at their position and follow
edits on either side; edits crossing an anchor mark it stale. Formatting alone
does not invalidate these empty anchors.
Issue rechecks in `book_spellcheck.py` inspect a saved model snapshot and
saved OCR chapter/removal evidence. The editor and book-changing actions are
locked during the check, while navigation remains available; results commit
only against the original revision, so changes from other windows cause a conflict.
They remap safely identifiable chapter and removal records,
revalidate joins, boundaries, and protected markup, remove unmappable records,
and discover current spelling and join findings. Removing a record does not
reverse its text or formatting changes; rechecks are undoable.
`suggest_word_joins` in `book_document.py` also scans the current page boundaries
during initialization and issue recheck. It proposes pending joins from
source-verified fragments, including styled text and Unicode hyphen variants,
without consulting the dictionary or changing text. Existing joins and explicit
paragraph decisions are preserved. Unsafe hyphenated boundaries receive manual
review warnings. Join details retain the actual hyphen and separator so
accept/reject can restore them rather than substituting an ASCII hyphen.
Document-backed export takes an immutable saved revision, blocks protected
blocks, and converts locally. DOCX/ODT output is checked against the source
block text before atomic replacement; Markdown uses HTML for some structure
and formatting. The legacy export path remains blocked for these projects.
A deletion's original formatting can be restored through undo.

The Qt view updates unchanged text and structure in place for review and style
commands and for undo/redo, and applies single-block text insertions, deletions,
and replacements in place when surrounding
styles and structure are unchanged. Other changes use a full render with layout
deferred until formatting is complete.
The immutable document caches its assembled text and run offsets. Issue and outline lists
reuse existing items when their order is unchanged, while updating labels,
locations, pending navigation, and boundary previews. Commands refresh them
immediately; typing defers the refresh by a short pause, and navigation that
reads the lists (next issue, outline, mark correct) flushes a pending refresh first.
Typing saves after a short idle pause; commands flush pending typing and save in
a write transaction. The editor supplies its previously loaded document to the
save operation, which checks both the revision and saved content before using it
for history; noncanonical or older serialization is validated through the
normal decoder. History stores compact
reversible run edits, shared position shifts, and exceptions rather than
copying every shifted block and review. Undo/redo verifies the saved document
against the expected history state before applying changes. The canonical JSON
and digest of recently saved documents are cached per item, so saves and
undo/redo re-encode only changed items; the stored content is still compared
in full, and a caller's copy that differs from it is ignored.

Publication metadata is independent of document history and can be saved before
OCR completes. The optional `publication_metadata` table is created on the
first nonempty save, with versioned JSON, a cover BLOB, and an optimistic
revision. Metadata and cover changes commit together; concurrent metadata
edits are rejected without discarding the dialog's inputs. The original
validated PNG/JPEG bytes are stored in the workspace database. Existing export
formats other than EPUB do not yet consume these fields. EPUB export checks the
document and metadata revisions together, uses the entered identifier when
present, and otherwise creates a project-persistent UUID on the first attempt.
EPUB output is atomically replaced only after the package is written.

## Legacy implementation reference

The remaining sections describe the older page-based implementation and its
database tables. They are retained for maintenance and do not describe the
current whole-book UI, recheck, or export workflow.

## Authoritative and derived data

Each workspace owns its source copy and SQLite database. Preserve both when
backing up or moving a project. Successful pages are not reprocessed by the
current application.

| Stored data | Contract |
| --- | --- |
| `pages.raw_text` | Original OCR Markdown for a completed page. Review and page edits must not rewrite it. |
| `pages.raw_response` | Original backend response, retained for diagnostics; failed pages may also retain a response. |
| `page_layout.layout_json` | Marker layout, when supplied, with optional ScanConverter indentation evidence. |
| `suggestions` | Raw-text replacement ranges, replacement text, and review decisions; also stores manual page-edit patches. |
| `suggestion_originals` | Original proposed replacement retained while a custom spelling correction is in use. |
| `project_dictionary` | Project-local approved words, keyed by Unicode-normalized, case-folded spelling; hides matching pending spelling suggestions without changing their decisions. |
| `chapters` | Titles, decisions, provenance, and nullable raw-text anchors, not modified page text. |
| `page_joins` | One decision per boundary, keyed by its left page, with the original fragment pair. |
| `paragraph_boundaries` | Optional per-boundary continue/separate override, with saved reviewed-text edge snapshots for staleness checks. Absence means automatic. |
| `page_edits`, `page_edit_changes`, `page_edit_superseded` | Persistent per-page undo history and its relationship to suggestion rows. |
| `book.md` | Derived UTF-8 Markdown snapshot, replaceable from the database once all selected pages are complete. |
| `projects\*.scanproject` | JSON opening pointers to workspace databases, not backups or another copy of review state. |

Neither the displayed page nor the assembled book is a new authoritative
transcription. Never reconstruct the database from `book.md` or store book-wide
heading/join changes back into `pages.raw_text`.

### Project-file contract

Desktop import calls `create_project_file` after `create_project` finishes.
The core creation API still returns a workspace path; other entry points
that should appear in the opening workflow must explicitly register it.
Registration reads the project name through a read-only SQLite connection and
does not update the database or generated book.

The file contains `{"version": 1, "database": "<path to project.sqlite3>"}`.
The database path is relative to the project file's parent on the same drive,
or absolute across drives. Resolve it against that parent, never the current
working directory. Keeping the `projects` and `workspaces` layout together
makes a moved app folder reopenable without rewriting the files.

Filenames use the saved project name and `.scanproject`, with numbered
suffixes for collisions. Creation exclusively reserves a name and then uses
`atomic_output` to replace the reservation with complete JSON. A write failure
cleans up the reservation instead of overwriting an existing project's file.
An interrupted process may leave an empty reservation; opening it reports an
invalid project file rather than treating it as a valid save.

`read_project_file` checks the extension, supported version, database path,
and database-file existence before handing the workspace to `WholeBookWindow.load_project`.
This prevents SQLite's default connection behavior from creating a new empty
database when a pointer is broken. The normal metadata/source validation and
Markdown recovery checks still run after resolution. Database-file selection
and automatic discovery of older workspaces are not supported by this workflow.

Workspace creation and pointer registration are separate operations. If
registration fails, the UI reports that the workspace was created and gives
its location; it must not imply that the already imported data was rolled back.
Deleting a pointer does not delete the workspace.

## Text coordinates

The legacy page-processing backend uses Python string indices, not byte offsets,
grapheme positions, or scan coordinates. Replacement ranges are half-open:
`[start, end)`.

There are three distinct text spaces:

1. **Raw page text:** `suggestions.start/end` and `chapters.raw_offset` refer to
   `pages.raw_text`. Every replacement's `original` must equal
   `raw_text[start:end]`. An insertion has `start == end`; a deletion has an
   empty replacement.
2. **Reviewed page text:** `page_text` calls `reviewed_text`, applying only
   accepted suggestions in `(start, end, id)` order. Accepted ranges must not
   overlap or stop matching the raw source. Pending, rejected, and superseded
   rows do not apply.
3. **Assembled book:** `assemble_book` adds chapter headings and resolves page
   boundaries. Positions in this output must not be used as page anchors.

For example, replacing raw `wrng` in `wrng book` with `wrong` moves `book` from
raw offset 5 to reviewed offset 6. A chapter before `book` remains stored at 5;
`chapter_position` computes its current reviewed position.

Use the existing mapping helpers rather than adjusting stored offsets:

- `raw_position` maps reviewed positions back to raw text. Positions strictly
  inside replacement text are rejected rather than guessed.
- `chapter_position` maps a stored raw anchor into reviewed text. A hidden
  anchor, or an anchor exactly at a nonempty manual insertion, becomes
  unplaced (`None`). This is derived visibility, not a new chapter status.
- `applied_spans` and `visible_position` support page-edit mapping, including
  boundaries around existing replacements.

Qt text cursors use UTF-16 code units. The whole-book editor's projection in
`whole_book_ui.py` converts between those units and Python indices; preserve
those conversions when changing editor position mapping.

LanguageTool also reports UTF-16 offsets; `language_tool.py` converts them to
Python offsets and validates the returned context. Findings without a
replacement retain the original text as a placeholder and set
`suggestions.no_replacement`; they cannot be accepted until the user supplies
a correction. Empty replacement text remains reserved for automatic removals.
The recheck worker reads saved raw OCR and replaces pending spelling rows one
page at a time, retaining reviewed decisions and protecting all retained spans,
including page edits and automatic removals. It does not rerun OCR. Project
dictionary filtering does not affect accepted/rejected decisions, the raw
text, or the separate pyspellchecker-based word-join decisions.

Chapter headings are assembly patches, not spelling suggestions. A matching
whole title line can be promoted to H1; otherwise the title is inserted.
Only genuine Setext underlines may be consumed. A separate thematic break
such as `---` must survive.

Page joins store fragment pairs rather than character offsets. Both pages'
review entries address the same boundary row. `join_is_current` rechecks the
fragments against reviewed text; an accepted stale join is not applied.
Chapter boundaries can block a join without changing its saved decision.
Paragraph continuation is separate from `page_joins`. Automatic continuation
uses ordinary-paragraph Markdown structure, lowercase prose and matched
unfinished double-quoted dialogue. When a saved layout edge block can be
matched uniquely to the visible edge text, its type and bounding boxes can veto
continuation across nearby non-prose. Missing or unmatched layout falls back to
text rules. New Marker OCR also compares the first visible text line's image
position with repeated body-text margins. A clear inset is saved in the layout
JSON with its block ID and prevents automatic paragraph continuation only while
that block still matches the first reviewed paragraph. It is an imperfect
heuristic; missing or ambiguous evidence does not force a break. Existing pages
are not reanalyzed. The review controls show the detected indent and manual
choices retain precedence; an accepted word join retains its existing priority.
The Automatic control's displayed result is computed by the same
`resolve_paragraph_boundary` logic used for assembly; do not infer it from
punctuation or stored decisions separately. Its tooltip includes boundary
warnings, including pending and stale word joins.

`paragraph_boundaries` stores explicit continue/separate choices keyed by the
left page; delete a row to restore automatic behavior. The final/initial 512
characters of reviewed text are retained as a boundary fingerprint. An edge
change makes the override stale, prevents its application, and produces a
preview/export warning and UI notice; choosing again records fresh edges.
Overrides are made through `book_changes`, so snapshots refresh after commit.
An explicit continue requires ordinary paragraphs and cannot cross a chapter or
an unresolved/stale word join. An accepted word join remains a no-space join;
a rejected word join allows explicit continuation with a space. Explicit
separation takes precedence even over an accepted word join, with a warning.
If a later change blocks a saved continuation, assembly reports the conflict
and preserves the break. Manual continuation can override layout and explicit
edge blank lines. Automatic continuation still respects them.

## Reversible edits and decisions

`save_page_edit(project, number, expected, edited)` operates on reviewed text:

1. Obtain the write transaction and compare current reviewed text with
   `expected`. A mismatch is a concurrent-change error; no edit is committed.
   The UI keeps the unsaved text available.
2. Diff current and edited text, expanding changes to cover existing
   replacements whole when necessary.
3. Map patches back to raw coordinates. Suggestions affected by changed
   spans or word boundaries become `superseded`; even deleting punctuation
   between two flagged word fragments can invalidate both suggestions.
4. Record their previous statuses in `page_edit_superseded`, and create
   accepted patch suggestions owned through `page_edit_changes`.
5. Require the reconstructed page text to equal `edited` exactly before the
   transaction can commit.

A no-op edit adds no history entry. Page editing does not run spell-check
again. Unrelated suggestion decisions are preserved.

`undo_page_edit` reverses only the latest saved edit on that page, ordered by
edit ID. It deletes that edit's patch suggestions, restores the recorded
statuses, and removes its history entry. Superseded rows must still have their
expected status or undo fails rather than overwriting newer changes. Earlier
edits remain undoable after reopening; this is not a whole-page snapshot or a
global undo stack.

Keep the separate undo paths distinct:

- Manual patches and superseded suggestions must use **Undo page edit**, not
  ordinary accept/reject controls.
- A custom spelling correction retains the first proposed replacement in
  `suggestion_originals`. Resetting the suggestion to pending restores it and
  removes that saved original; changing the custom correction repeatedly
  must not replace the first proposal.
- OCR header/footer removals are accepted empty replacements. The UI's Undo
  restores their automatic accepted default, whereas Reject restores the
  removed text.
- Page joins have an explicit `default_status`; resetting a join restores
  that default rather than always making it pending.

Staleness is generally computed from current text and anchors, not persisted as
a `stale` status. Do not confuse it with the persisted `superseded` state.

## Database upgrades and transaction boundaries

Schema compatibility currently uses additive, idempotent `ensure_*` helpers,
not a numbered migration runner. `create_project` creates the base
`metadata`, `pages`, and `suggestions` tables and ensures the feature tables.
Opening a project also ensures join, chapter/layout, custom-correction, and
page-edit storage before using those features. Core entry points include
compatibility setup as needed for callers that do not open through the GUI.
Legacy projects without `source_type` are treated as archive-backed.

Opening also runs `backfill_reviewable_boundaries`: it adds missing pending
joins for supported capitalized/short fragments on completed adjacent pages.
It preserves existing decisions and does not regenerate chapter candidates
or rerun OCR. Schema setup alone does not recreate missing historical layout.

When extending storage, preserve existing OCR, decisions, and undo relationships;
use the established setup helpers for additive tables and keep repeated setup
safe. Test both a fresh workspace and an older workspace missing the relevant
feature tables or metadata. A future non-additive schema change needs an
explicit migration design, not just another `CREATE TABLE IF NOT EXISTS`.
Before applying a migration to real data, stop the app and worker and back up
the whole workspace. Develop migration tests on isolated workspaces.

`connect` enables foreign keys, commits on success, rolls back a failing
transaction, and explicitly closes the connection. Native
`with sqlite3.connect(...)` does not itself close a connection; explicit
closure matters for Windows file handles and temporary-project cleanup.
Foreign-key cascades maintain the history links when patch suggestions or
edit records are deleted.

Use `book_changes` for existing OCR/review/edit/chapter/join mutations that
affect assembled text. It owns `BEGIN IMMEDIATE`; do not nest another
transaction start inside it. OCR inference happens before this transaction;
successful page text, suggestions, layout, candidates, and adjacent boundary
proposals are then saved together.

Before committing, `book_changes` compares chapter-heading conflicts before
and after the mutation, even when other pages remain incomplete. It rejects
new conflicting chapter-ID pairs. Existing conflicts from older versions may
remain while being repaired incrementally. Overlap checks use reviewed-text
replacement spans, not just equal raw anchors: an insertion inside a promoted
title conflicts, but touching endpoints do not. Assembly checks the same rule.

## Markdown generation, failures, and recovery

Database changes and the generated file are deliberately **not one atomic
transaction**:

1. `book_changes` validates and commits the SQLite mutation.
2. It calls `save_book_markdown` in a separate transaction.

If phase 1 fails, that mutation rolls back. If phase 2 fails, the database
change remains saved and the caller receives an explicit
`Changes were saved, but book.md could not be updated: ...` error. Do not
interpret every exception from a mutator as proof of rollback or blindly
replay the change; reload authoritative state before deciding what to retry.

`save_book_markdown` holds its own `BEGIN IMMEDIATE` transaction through
assembly and snapshot replacement, serializing cache generation with writers
from other application processes. It removes a stale snapshot and returns
`None` if there are no pages or any selected page is incomplete. Otherwise it
returns `(markdown, warnings)`, with a trailing newline for nonempty text.

Writes use `atomic_output`: create a temporary sibling file, replace the
destination only on success, and clean up the temporary file. An assembly or
replacement failure may leave an older snapshot; its existence does not prove
it is current.

Recovery behavior must stay distinct from export validation:

- Opening validates required project metadata and the owned source, then
  attempts Markdown generation. A generation failure is reported but must
  not prevent an otherwise usable project from opening for review.
- For legacy overlaps, reject, remove, or reposition conflicting chapters.
  One repair may commit while generation still reports another conflict.
  Once the remaining conflicts or file-access problems are resolved, retry
  generation by reopening or exporting.
- Preview assembles from the database in a read transaction; it does not read
  cached Markdown. Export refreshes the snapshot and must not fall back to an
  older file after a generation error.
- Review warnings are returned separately, never inserted into book text.
  The GUI allows unresolved-review export only after confirmation; missing
  pages and assembly errors still block it.
- DOCX/ODT conversion is local and sandboxed, fails on converter warnings, and
  atomically replaces the requested export only after success. Failure must
  preserve an existing destination file.

This recovery path is not a promise to repair a corrupt database or restore a
missing source copy.

## Regression coverage

Use isolated workspaces and fixtures inside the project folder, never a user's
active book, when testing these contracts:

- [Core tests](tests/test_core.py): raw-text preservation, coordinate mapping,
  dependent-suggestion supersession, per-page undo, concurrent edits, chapter
  visibility, joins, and legacy feature-table setup.
- [Export tests](tests/test_exports.py): snapshot updates, heading promotion,
  overlap rollback before and after OCR completion, incremental legacy repair,
  post-commit file failures, and real document output.
- [Whole-book GUI tests](tests/test_whole_book_ui.py): import and reopening,
  review and undo, project switching, and export behavior.
- [RAR tests](tests/test_rar.py): archive handling and CBR import and reopening.
- [Project-file tests](tests/test_project_files.py): read-only registration,
  duplicate names, relative-path portability, malformed or missing targets,
  and failed-write cleanup.

The [README test command](USER_GUIDE.md#tests) runs these along with the import and
worker tests. These integration tests use fake OCR results; they do not
establish model transcription accuracy.
